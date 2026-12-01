"""Shared-context SSO concurrency and authentication loss, without production Jira."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.auth.base import PRIO_WRITE, SessionExpired, UpstreamUnavailable, write_upstream
from app.auth.sso_session import SsoSessionProvider


@pytest.fixture
def provider(monkeypatch):
    import sys
    from types import ModuleType
    context = SimpleNamespace()
    browser = SimpleNamespace(new_context=lambda **_: context, is_connected=lambda: True,
                              close=lambda: None)
    api = ModuleType("playwright.async_api")
    api.async_playwright = lambda: SimpleNamespace(start=lambda: SimpleNamespace(stop=lambda: None))
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    monkeypatch.setattr("app.auth.sso_session._launch", lambda *_a, **_k: browser)
    store = SimpleNamespace(any_exists=lambda: True, merged=lambda: {"cookies": []})
    provider = SsoSessionProvider("http://127.0.0.1", store)
    yield provider
    provider.close()
    provider._thread.join(timeout=2)


def test_slow_reads_leave_write_capacity_and_bound_actual_read_execution(provider):
    entered, release = threading.Event(), threading.Event()
    lock = threading.Lock()
    active = peak = 0

    async def slow():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 3:
                entered.set()
        try:
            while not release.is_set():
                await asyncio.sleep(.005)
            return "read"
        finally:
            with lock:
                active -= 1

    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            reads = [pool.submit(provider._submit, slow, lane="read") for _ in range(10)]
            try:
                assert entered.wait(2)
                write = pool.submit(provider._submit, lambda: "saved", lane="write", may_commit=True)
                assert write.result(timeout=1) == "saved"
                assert not any(read.done() for read in reads)
                assert peak == 3
            finally:
                release.set()
            assert [read.result(timeout=2) for read in reads] == ["read"] * 10
    finally:
        release.set()
        provider.close()
        provider._thread.join(timeout=2)


def test_interactive_fresh_read_and_mutation_finish_while_all_history_read_slots_are_full(provider, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    active = 0
    posts = []

    async def fetch(path, params, as_text, quiet=False):
        nonlocal active
        if path.startswith("/history/"):
            active += 1
            if active == 3:
                entered.set()
            try:
                while not release.is_set():
                    await asyncio.sleep(.005)
                return {"history": path}
            finally:
                active -= 1
        return "fresh text" if as_text else {"fresh": True}

    async def write(method, path, body, params):
        posts.append((method, path))
        return {"saved": True}

    monkeypatch.setattr(provider, "_fetch", fetch)
    monkeypatch.setattr(provider, "_write", write)
    with ThreadPoolExecutor(max_workers=6) as pool:
        histories = [pool.submit(provider.get_json, "/history/%d" % i) for i in range(3)]
        try:
            assert entered.wait(1) and active == 3
            fresh = pool.submit(provider.get_json, "/fresh-item", priority=PRIO_WRITE)
            assert fresh.result(timeout=1) == {"fresh": True}
            def fresh_text():
                with write_upstream():
                    return provider.get_text("/fresh-item")
            assert pool.submit(fresh_text).result(timeout=1) == "fresh text"
            assert pool.submit(provider.post_json, "/save", {}).result(timeout=1) == {"saved": True}
            assert active == 3 and not any(history.done() for history in histories)
            assert posts == [("post", "/save")]
        finally:
            release.set()
        assert [history.result(timeout=1) for history in histories] == [
            {"history": "/history/0"}, {"history": "/history/1"}, {"history": "/history/2"}]


def test_running_mutation_retains_receipt_while_other_reads_and_queued_writes_progress(provider):
    entered, release = threading.Event(), threading.Event()
    commits = []

    async def mutation():
        entered.set()
        while not release.is_set():
            await asyncio.sleep(.005)
        commits.append("first")
        return {"id": "saved-once"}

    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(provider._submit, mutation, wait=.04, lane="write", may_commit=True)
        assert entered.wait(1)
        try:
            with pytest.raises(UpstreamUnavailable) as caught:
                first.result(timeout=1)
            operation = caught.value.pending_operation
            assert provider.settling and not operation.done
            queued = pool.submit(provider._submit, lambda: commits.append("second"),
                                 lane="write", may_commit=True)
            read = pool.submit(provider._submit, lambda: "readable", lane="read")
            assert read.result(timeout=1) == "readable"
            assert not queued.done() and commits == []
        finally:
            release.set()
        assert queued.result(timeout=1) is None
        assert operation.done and operation.result_now() == {"id": "saved-once"}
        assert commits == ["first", "second"]
        assert not provider.broken and not provider.settling


def test_exclusive_auth_work_drains_mutations_before_changing_shared_context(provider):
    entered, release = threading.Event(), threading.Event()
    order = []
    async def mutation():
        entered.set()
        while not release.is_set():
            await asyncio.sleep(.005)
        order.append("committed")
    with ThreadPoolExecutor(max_workers=3) as pool:
        write = pool.submit(provider._submit, mutation, lane="write", may_commit=True)
        assert entered.wait(1)
        renew = pool.submit(provider._submit, lambda: order.append("renewed"), lane="exclusive")
        try:
            with provider._jobs.not_empty:
                assert provider._jobs.not_empty.wait_for(lambda: provider._jobs._qsize() == 1, timeout=1)
            assert not renew.done() and order == []
        finally:
            release.set()
        write.result(timeout=1)
        renew.result(timeout=1)
        assert order == ["committed", "renewed"]


def test_dispatcher_failure_wakes_queue_but_keeps_dispatched_mutation_until_actual_completion(provider):
    entered, release, disposed = threading.Event(), threading.Event(), threading.Event()
    provider._browser.close = disposed.set
    commits = []

    async def mutation():
        entered.set()
        while not release.is_set():
            await asyncio.sleep(.005)
        commits.append("once")
        return {"id": "actual-completion"}

    with ThreadPoolExecutor(max_workers=3) as pool:
        write = pool.submit(provider._submit, mutation, wait=.04, lane="write", may_commit=True)
        assert entered.wait(1)
        try:
            with pytest.raises(UpstreamUnavailable) as caught:
                write.result(timeout=1)
            operation = caught.value.pending_operation
            # Malformed execution configuration raises inside the real dispatcher,
            # after one mutation is already native work and before this read starts.
            provider.MAX_PARALLEL_READS = object()
            waiting = pool.submit(provider._submit, lambda: pytest.fail("queued read dispatched"), lane="read")
            with pytest.raises(UpstreamUnavailable):
                waiting.result(timeout=1)
            assert provider.broken and provider._thread.is_alive()
            assert not operation.done and not disposed.is_set() and commits == []
        finally:
            release.set()
        provider._thread.join(timeout=2)
        assert not provider._thread.is_alive() and disposed.is_set()
        assert operation.done and operation.result_now() == {"id": "actual-completion"}
        assert commits == ["once"]


def test_local_browser_held_history_does_not_block_edit_or_save_and_auth_recovers(monkeypatch):
    """One real browser/context; local HTTP verifies cookies, overlap and rolling auth."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import os
    import time
    from app.auth import sso_session

    api = pytest.importorskip("playwright.async_api")
    executable = os.environ.get("LTM_BROWSER_EXECUTABLE")
    original_launch = sso_session._launch
    launches = []
    def launch(p, headless):
        launches.append(1)
        if executable:
            return p.chromium.launch(executable_path=executable, headless=headless, timeout=30_000)
        return original_launch(p, headless)
    monkeypatch.setattr(sso_session, "_launch", launch)
    history_entered, release = threading.Event(), threading.Event()
    history_lock = threading.Lock()
    seen, state = [], {"expired": False, "edit_count": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            with history_lock:
                seen.append((self.path, self.headers.get("Cookie")))
                if sum(path.startswith("/history/") for path, _cookie in seen) == 3:
                    history_entered.set()
            if self.path.startswith("/history/"):
                assert release.wait(5)
            if self.path == "/editmeta":
                # Repeatable irregular latency on success and expired-session responses.
                delays = [.03, .005, .06, .01]
                delay = delays[state["edit_count"] % len(delays)]
                state["edit_count"] += 1
                time.sleep(delay)
            denied = state["expired"] and self.path != "/renew"
            self.send_response(401 if denied else 200)
            self.send_header("Content-Type", "application/json")
            if self.path == "/renew":
                self.send_header("Set-Cookie", "session=renewed; Path=/")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True}).encode())

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    store = SimpleNamespace(any_exists=lambda: True, merged=lambda: {"cookies": [
        {"name": "session", "value": "initial", "domain": "127.0.0.1", "path": "/",
         "expires": -1, "httpOnly": True, "secure": False, "sameSite": "Lax"}], "origins": []})
    provider = None
    try:
        try:
            provider = SsoSessionProvider(base, store)
        except api.Error as exc:
            if not executable and "Executable doesn't exist" in str(exc):
                pytest.skip("Optional Chromium binary is not installed in this environment")
            raise
        context = provider._context
        with ThreadPoolExecutor(max_workers=6) as pool:
            held = [pool.submit(provider.get_json, "/history/%d" % i) for i in range(3)]
            try:
                assert history_entered.wait(3)
                def fresh_item_and_metadata():
                    with write_upstream():
                        return provider.get_json("/fresh-item"), provider.get_json("/editmeta")
                assert pool.submit(fresh_item_and_metadata).result(timeout=2) == ({"ok": True}, {"ok": True})
                assert pool.submit(provider.post_json, "/save", {"text": "draft"}).result(timeout=2) == {"ok": True}
                assert not any(history.done() for history in held)
            finally:
                release.set()
            assert [history.result(timeout=2) for history in held] == [{"ok": True}] * 3
        # Authentication work may drain every lane; exercise it after all held
        # history requests have physically completed rather than bypassing that barrier.
        state["expired"] = True
        for _ in range(2):
            with pytest.raises(SessionExpired):
                provider.get_json("/editmeta")
            assert not provider.broken
        state["expired"] = False
        assert provider.get_json("/renew") == {"ok": True}
        assert provider.get_json("/editmeta") == {"ok": True}
        assert {path for path, _cookie in seen if path.startswith("/history/")} == {
            "/history/0", "/history/1", "/history/2"}
        assert all(cookie == "session=initial" for path, cookie in seen if path.startswith("/history/"))
        assert ("/fresh-item", "session=initial") in seen
        assert ("/editmeta", "session=initial") in seen
        assert ("/save", "session=initial") in seen
        assert sum(path == "/save" for path, _cookie in seen) == 1
        assert seen[-1] == ("/editmeta", "session=renewed")
        assert provider._context is context and launches == [1]
    finally:
        release.set()
        if provider is not None:
            provider.close()
            provider._thread.join(timeout=3)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
