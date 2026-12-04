"""Real same-origin HTTP/1.1 control capacity with slow business response bodies."""
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from support.browser import launch_chromium
from support.paths import STATIC_ROOT


@pytest.fixture
def tracking_http1_server():
    condition, business_gate, requests = threading.Condition(), threading.Event(), []

    class Handler(SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/control-pool-fixture":
                body = b"<!doctype html><html><body>HTTP/1 API fixture</body></html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path.startswith("/api/"):
                self.api_response()
            else:
                super().do_GET()

        def do_POST(self):
            self.api_response()

        def api_response(self):
            path = urlsplit(self.path).path
            business = path.startswith("/api/test/slow-")
            fast = path in {'/api/login', '/api/status', '/api/app/quit', '/api/app/update-restart'}
            kind = "management" if fast else "refresh" if path == '/api/refresh' else "probe" if path == '/api/auth/probe' else "business" if business else "edit" if path == '/api/ticket/DL-1' else "stream" if path == "/api/mytasks/stream" else "bounded" if "/bound-" in path else (
                "cancel" if self.command == "POST" else "status" if path.endswith("/status") else "history")
            gate = business_gate if business else threading.Event()
            if fast or kind == 'refresh':
                gate.set()
            body = json.dumps({"kind": kind, "ok": True}).encode()
            with condition:
                requests.append({"target": self.path, "kind": kind, "method": self.command,
                                 "version": self.request_version, "gate": gate})
                condition.notify_all()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                # Headers arrive, but the connection remains occupied until its
                # JSON body completes. A fetch-header-only permit is insufficient.
                self.wfile.write(body[:1])
                self.wfile.flush()
                gate.wait(15)
                self.wfile.write(body[1:])
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    class Server(ThreadingHTTPServer):
        request_queue_size = 128
        daemon_threads = True

    server = Server(("127.0.0.1", 0), partial(Handler, directory=str(STATIC_ROOT)))
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()

    def received(kind, expected=None):
        with condition:
            if expected is not None:
                assert condition.wait_for(lambda: sum(item["kind"] == kind for item in requests) >= expected, 5), (
                    f"Expected {expected} {kind} requests, received {requests}")
            return [item for item in requests if item["kind"] == kind]

    try:
        yield f"http://127.0.0.1:{server.server_port}", received, business_gate
    finally:
        business_gate.set()
        with condition:
            for item in requests:
                item["gate"].set()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_tracking_controls_bypass_six_reads_and_two_writes_but_remain_bounded(tracking_http1_server):
    origin, received, business_gate = tracking_http1_server
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as driver:
        browser = launch_chromium(driver)
        try:
            page = browser.new_page()
            page.goto(origin + "/control-pool-fixture")
            page.evaluate("""async () => {
              window.api = (await import('/lib/api.js')).api;
              window.businessDone = 0;
              window.business = [
                ...Array.from({length:6},(_,i)=>api.raw('/api/test/slow-read-'+i)),
                ...Array.from({length:2},(_,i)=>api.raw('/api/test/slow-write-'+i,{method:'POST',mutation:true}))
              ].map(request=>request.finally(()=>businessDone++));
            }""")
            # Reserve two connections for management and one payload slot for
            # fresh editing/tracking while ordinary reads and writes are held.
            assert len(received("business", 3)) == 3
            page.evaluate("""() => {
              window.editDone=false;
              window.editRequest=api.ticket('DL-1',true).then(()=>editDone=true);
            }""")
            edit = received('edit', 1)[0]
            assert '?fresh=1' in edit['target']
            edit['gate'].set()
            page.wait_for_function('editDone')
            assert page.evaluate('businessDone') == 0, 'fresh editor read bypasses held history connections'
            page.evaluate("""() => {
              window.streamController=new AbortController();
              window.streamDone=null;
              window.streamRequest=api.myTasksStream({},()=>{},streamController.signal).then(
                ()=>streamDone='done',error=>streamDone=error.name);
              window.controlDone=[];
              window.controlRequests=[
                api.raw('/api/tracking/runs/r/status'),
                api.raw('/api/tracking/runs/r/cancel?view=status',{method:'POST',mutation:true}),
                api.raw('/api/tracking/runs?view=status')
              ].map(request=>request.then(value=>controlDone.push(value.kind)));
            }""")
            status = received("status", 1)[0]
            assert not received("cancel")
            assert not received("history")
            assert not received("stream"), 'NDJSON shares business network admission'
            assert len(received("business")) == 3
            assert status["version"] == "HTTP/1.1"
            status["gate"].set()
            cancel = received("cancel", 1)[0]
            cancel["gate"].set()
            history = received("history", 1)[0]
            history["gate"].set()
            page.wait_for_function("controlDone.length===3")
            assert page.evaluate("businessDone") == 0
            page.evaluate("streamController.abort()")
            page.wait_for_function("streamDone==='AbortError'")
            assert not received("stream")

            # Controls retain every request, including requests beyond the old
            # eight-waiter cap, while occupied payload connections stay bounded.
            page.evaluate("""() => {
              window.boundDone=[];
              window.boundRequests=Array.from({length:11},(_,i)=>
                api.raw('/api/tracking/runs/bound-'+i+'/status').then(
                  ()=>boundDone.push({ok:true}),
                  error=>boundDone.push({code:error.code,executed:error.executed})));
            }""")
            assert len(received("bounded", 1)) == 1
            assert page.evaluate("boundDone") == []
            for index in range(11):
                assert len(received("bounded")) <= index + 2
                received("bounded", index + 1)[index]["gate"].set()
            page.wait_for_function("boundDone.length===11")
            assert len(received("bounded")) == 11
            assert page.evaluate("boundDone.every(row=>row.ok)")
            assert len(received("business")) == 3
            assert page.evaluate("businessDone") == 0
            business_gate.set()
            page.wait_for_function("businessDone===8")
            business_requests = received("business", 8)
            assert sum(item["method"] == "GET" for item in business_requests) == 6
            assert sum(item["method"] == "POST" for item in business_requests) == 2
        finally:
            browser.close()


def test_top_priority_actions_reach_http1_server_with_data_edit_and_probe_held(tracking_http1_server):
    origin, received, _gate = tracking_http1_server
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as driver:
        browser = launch_chromium(driver)
        try:
            page = browser.new_page()
            page.goto(origin + '/control-pool-fixture')
            page.evaluate("""async () => {
              window.api=(await import('/lib/api.js')).api;
              window.held=[...Array.from({length:6},(_,i)=>api.raw('/api/test/slow-read-'+i)),
                ...Array.from({length:2},(_,i)=>api.raw('/api/test/slow-write-'+i,{method:'POST',mutation:true})),
                api.ticket('DL-1',true),api.authProbe()];
            }""")
            received('business', 3)
            received('edit', 1)
            received('probe', 1)
            page.evaluate("""() => {
              window.managementDone=false;
              window.management=Promise.all([api.login(),api.updateRestart(),
                api.raw('/api/app/quit',{method:'POST'}),api.raw('/api/status')]).then(()=>managementDone=true);
            }""")
            page.wait_for_function('managementDone', timeout=3000)
            assert len(received('management')) == 4
            assert len(received('business')) == 3
            assert all(not item['gate'].is_set() for kind in ['business', 'edit', 'probe'] for item in received(kind))
        finally:
            browser.close()


def test_rendered_refresh_stream_bypasses_held_business_bodies(tracking_http1_server):
    origin, received, _gate = tracking_http1_server
    pw = pytest.importorskip('playwright.sync_api')
    with pw.sync_playwright() as driver:
        browser = launch_chromium(driver)
        try:
            page = browser.new_page()
            page.goto(origin + '/control-pool-fixture')
            page.evaluate("""async () => {
              const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
              const {default:Refresh}=await import('/components/ui/FloatingRefresh.js');
              window.api=(await import('/lib/api.js')).api;
              document.body.innerHTML='<div id="app"></div>';
              createApp({components:{Refresh},template:'<Refresh/>'}).mount('#app');
              window.dataDone=0;window.streamDone=false;
              window.addEventListener('data-refresh',e=>e.detail.waitUntil(
                api.myTasksStream({},()=>{}).then(()=>window.streamDone=true)));
              window.data=Array.from({length:6},(_,i)=>api.raw('/api/test/slow-read-'+i).then(()=>dataDone++));
            }""")
            received('business', 2)
            button = page.get_by_role('button', name='강제 새로고침')
            button.click()
            received('probe', 1)[0]['gate'].set()
            received('refresh', 1)
            stream = received('stream', 1)[0]
            assert page.evaluate('dataDone') == 0
            stream['gate'].set()
            page.wait_for_function('streamDone')
            pw.expect(button).not_to_have_class('fab-refresh busy')
            assert page.evaluate('dataDone') == 0
        finally:
            browser.close()
