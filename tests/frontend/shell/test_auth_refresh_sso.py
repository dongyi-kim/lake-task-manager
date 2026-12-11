"""Real rendered refresh and native SSO against expiring, delayed local Jira cookies."""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from app.auth.base import SessionExpired, write_upstream
from app.auth.sso_session import SsoSessionProvider
from app.auth.sso_store import SsoStore
from app.infra.cache import Cache
from app.infra.settings import get_settings
from app.jira.jira_client import JiraClient
from support.browser import launch_chromium
from support.paths import STATIC_ROOT


@pytest.mark.parametrize('entry', ['refresh', 'idle-return'])
def test_refresh_survives_pending_native_renewal_and_queued_reads_twice(tmp_path, monkeypatch, entry):
    pw = pytest.importorskip('playwright.sync_api')
    executable = os.environ.get('LTM_BROWSER_EXECUTABLE')
    if executable:
        monkeypatch.setattr('app.auth.sso_session._launch', lambda p, headless:
            p.chromium.launch(executable_path=executable, headless=headless))
    release_history, callback, renewing = threading.Event(), threading.Event(), threading.Event()
    history_ready, probe_done, refreshed = threading.Event(), threading.Event(), threading.Event()
    state = dict(epoch=0, histories=0, probes=0, refreshes=0, logins=0)

    class Jira(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, value=None, **headers):
            body = json.dumps(value or {}).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            for name, value in headers.items():
                self.send_header(name.replace('_', '-'), value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_GET(self):
            if self.path.startswith('/history/'):
                state['histories'] += 1
                if state['histories'] % 3 == 0:
                    history_ready.set()
                release_history.wait(30)
                return self.reply(200, {'history': []})
            if self.path == '/callback':
                renewing.set()
                callback.wait(30)
                return self.reply(302, Location='/', Set_Cookie=f"JIRA=epoch{state['epoch']}; Path=/; HttpOnly")
            authenticated = f"JIRA=epoch{state['epoch']}" in self.headers.get('Cookie', '')
            if self.path == '/':
                return self.reply(200) if authenticated else self.reply(302, Location='/callback')
            return self.reply(200, {'name': 'fixture-user', 'epoch': state['epoch']}) if authenticated else self.reply(401)

    jira = ThreadingHTTPServer(('127.0.0.1', 0), Jira)
    threading.Thread(target=jira.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{jira.server_port}'
    store = SsoStore(str(tmp_path / 'session.json'), {'jira': base})
    store.save('jira', {'cookies': [{'name': 'JIRA', 'value': 'epoch0', 'domain': '127.0.0.1',
        'path': '/', 'expires': -1, 'httpOnly': True, 'secure': False, 'sameSite': 'Lax'}], 'origins': []})
    session, cache, bridge = None, None, None
    try:
        try:
            session = SsoSessionProvider(base, store)
        except Exception as error:
            if not executable and "Executable doesn't exist" in str(error):
                pytest.skip('Optional Chromium binary is not installed')
            raise
        settings = SimpleNamespace(**vars(get_settings()))
        settings.jira_env, settings.jira_base = 'prod', base
        settings.confluence_base = settings.bitbucket_base = ''
        settings.jira_state_path = str(tmp_path / 'session.json')
        settings.auth_targets = [('Jira', base, ['/rest/api/2/myself'])]
        cache = Cache(':memory:')
        client = JiraClient(settings, cache)
        client._provider, client._provider_built = session, True
        client.AUTH_PROBE_WAIT_SECONDS = .05

        class UI(SimpleHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                if path == '/fixture':
                    body = b'''<!doctype html><html><meta charset="utf-8"><body><div id="app"></div>
                      <script type="module">
                        import {createApp} from '/vendor/vue.esm-browser.prod.js';
                        import Refresh from '/components/ui/FloatingRefresh.js';
                        import Login from '/components/ui/LoginOverlay.js';
                        import {api} from '/lib/api.js';window.api=api;window.finished=0;window.refreshed=0;
                        import {installAuthActivityProbe} from '/lib/authActivity.js';
                        window.idleClock=0;window.idleChecks=0;
                        const probe=api.authProbe;api.authProbe=async()=>{try{return await probe();}finally{idleChecks++;}};
                        window.startIdleObserver=()=>installAuthActivityProbe(api,{now:()=>idleClock});
                        window.addEventListener('data-refresh',e=>e.detail.waitUntil(
                          api.raw('/api/read/refreshed').then(()=>window.refreshed++)));
                        createApp({components:{Refresh,Login},template:`<main><textarea aria-label="draft">keep draft</textarea>
                          <Refresh/><Login/></main>`}).mount('#app');
                      </script></body></html>'''
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                if not path.startswith('/api/'):
                    return super().do_GET()
                try:
                    if path.startswith('/api/read/'):
                        value = session.get_json('/read/' + path.rsplit('/', 1)[1])
                    elif path == '/api/ticket/DL-1':
                        with write_upstream():
                            value = session.get_json('/fresh')
                    else:
                        value = {'needLogin': client.needs_login(), 'down': False, 'mode': 'ok'}
                    return Jira.reply(self, 200, value)
                except SessionExpired:
                    client.mark_session_dead('fixture expired response')
                    return Jira.reply(self, 401, {'needLogin': True})

            def do_POST(self):
                path = urlsplit(self.path).path
                if path == '/api/auth/probe':
                    value = client.proactive_auth_probe(force=True, wait=True)
                    state['probes'] += 1
                    probe_done.set()
                elif path == '/api/refresh':
                    state['refreshes'] += 1
                    refreshed.set()
                    value = {'status': 'refreshed'}
                else:
                    state['logins'] += 1
                    value = {'ok': True}
                Jira.reply(self, 200, value)

        bridge = ThreadingHTTPServer(('127.0.0.1', 0), partial(UI, directory=str(STATIC_ROOT)))
        threading.Thread(target=bridge.serve_forever, daemon=True).start()
        with pw.sync_playwright() as driver, ThreadPoolExecutor(max_workers=4) as pool:
            browser = launch_chromium(driver)
            try:
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.clock.install()
                page.goto(f'http://127.0.0.1:{bridge.server_port}/fixture')
                button = page.get_by_role('button', name='강제 새로고침')
                pw.expect(button).to_be_visible()
                if entry == 'idle-return':
                    page.evaluate('() => {window.stopIdleObserver=startIdleObserver();}')
                    page.wait_for_function('idleChecks===1')
                for epoch in (1, 2):
                    release_history.clear(); callback.clear(); renewing.clear(); history_ready.clear(); probe_done.clear(); refreshed.clear()
                    histories = [pool.submit(session.get_json, f'/history/{epoch}/{i}') for i in range(3)]
                    assert history_ready.wait(3)
                    state['epoch'] = epoch
                    renewal = pool.submit(client.proactive_auth_probe, force=True, wait=True)
                    assert renewing.wait(5)
                    page.evaluate("epoch => {window.work=Array.from({length:8},(_,i)=>api.raw('/api/read/'+epoch+'-'+i).then(()=>finished++));}", epoch)
                    if entry == 'refresh':
                        with page.expect_response('**/api/auth/probe?recover=1') as response:
                            button.click()
                        assert response.value.json()['pending']
                    else:
                        page.evaluate("idleClock+=3*60*60*1000;window.dispatchEvent(new Event('focus'))")
                    assert probe_done.wait(3)
                    if entry == 'refresh':
                        pw.expect(button).to_have_class('fab-refresh busy auth')
                        button.click()  # Coalesced while authentication is still pending.
                    assert state['refreshes'] == (epoch - 1 if entry == 'refresh' else 0) and state['logins'] == 0
                    callback.set()
                    assert renewal.result(timeout=12)['ok']
                    page.clock.fast_forward(5001)
                    if entry == 'refresh':
                        page.wait_for_function("()=>document.querySelector('.fab-refresh').classList.contains('busy') && !document.querySelector('.fab-refresh').classList.contains('auth')")
                        assert refreshed.wait(2)
                        assert state['refreshes'] == epoch
                    assert not any(future.done() for future in histories)
                    page.evaluate("() => {window.editReady=false;window.fresh=api.ticket('DL-1',true).then(()=>window.editReady=true);}")
                    page.wait_for_function('window.editReady')
                    release_history.set()
                    assert all(future.result(timeout=3) == {'history': []} for future in histories)
                    page.wait_for_function('target=>finished===target*8', arg=epoch)
                    assert page.evaluate('refreshed') == (epoch if entry == 'refresh' else 0)
                    pw.expect(button).not_to_have_class('fab-refresh busy')
                    pw.expect(page.get_by_label('draft')).to_have_value('keep draft')
                    assert page.url.endswith('/fixture') and state['logins'] == 0
                    page.evaluate('window.editReady=false')
                assert not errors
            finally:
                release_history.set(); callback.set()
                browser.close()
    finally:
        release_history.set(); callback.set()
        if bridge:
            bridge.shutdown(); bridge.server_close()
        if session:
            session.close(); session._thread.join(timeout=3)
        if cache:
            cache.close()
        jira.shutdown(); jira.server_close()
