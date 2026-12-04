"""Management remains usable while Jira work and default worker threads cannot run."""
import asyncio
import threading
import time

import anyio
import httpx

from app.auth.base import UpstreamBusy
from app.infra.request_admission import RequestAdmissionMiddleware


def test_login_probe_restart_quit_and_status_bypass_work_and_default_threads(monkeypatch):
    import app.main as main
    calls = []
    monkeypatch.setattr(main, 'api_status', lambda: {'mode': 'authenticating', 'needLogin': True})
    monkeypatch.setattr(main, 'request_service_login', lambda service: calls.append('login') or {'ok': True, 'pending': True})
    monkeypatch.setattr(main, 'request_restart', lambda: calls.append('restart') or {'action': 'restart'})
    monkeypatch.setattr(main, 'request_quit', lambda: calls.append('quit') or {'action': 'quit'})
    monkeypatch.setattr(main._client, 'proactive_auth_probe', lambda **kwargs: calls.append('probe') or {'ok': True})
    pressured = [True]
    def pressure():
        if pressured[0]:
            raise UpstreamBusy('memory unavailable')
    middleware = RequestAdmissionMiddleware(main.app, capacity=1, pressure_check=pressure)
    entered, released = threading.Event(), threading.Event()

    async def run():
        limiter = anyio.to_thread.current_default_thread_limiter()
        previous = limiter.total_tokens
        limiter.total_tokens = 1
        def hold():
            entered.set()
            assert released.wait(8)
        held = asyncio.create_task(anyio.to_thread.run_sync(hold))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=middleware), base_url='http://127.0.0.1:4457') as client:
            writes = []
            try:
                with anyio.fail_after(2):
                    while not entered.is_set():
                        await anyio.sleep(.005)
                writes = [asyncio.create_task(client.post('/api/test-unavailable-write')) for _ in range(3)]
                with anyio.fail_after(2):
                    while not middleware.activity.get('http'):
                        await anyio.sleep(.005)
                with anyio.fail_after(2):
                    replies = await asyncio.gather(client.get('/api/status'), client.post('/api/login'),
                        client.post('/api/auth/probe?recover=1'), client.post('/api/app/update-restart'), client.post('/api/app/quit'))
                assert all(response.status_code == 200 for response in replies)
                assert set(calls) == {'login', 'probe', 'restart', 'quit'}
                assert not released.is_set() and all(not write.done() for write in writes)
            finally:
                pressured[0] = False
                for task in writes:
                    task.cancel()
                released.set()
                await asyncio.gather(held, *writes, return_exceptions=True)
                limiter.total_tokens = previous
    anyio.run(run)


def test_status_metadata_lock_cannot_block_control_routes(monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, '_STATUS_SNAPSHOT', {'value': None, 'at': 0.0, 'running': False})
    entered, released = threading.Event(), threading.Event()
    original = main._client.upstream_state
    def slow_metadata():
        entered.set()
        released.wait(2)
        return original()
    monkeypatch.setattr(main._client, 'upstream_state', slow_metadata)
    monkeypatch.setattr(main, 'request_service_login', lambda _: {'ok': True})
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://127.0.0.1:4457') as client:
            started = time.monotonic()
            try:
                status = await client.get('/api/status')
                login = await client.post('/api/login')
                assert status.status_code == login.status_code == 200
                assert time.monotonic() - started < .5
                assert entered.is_set() and not released.is_set()
            finally:
                released.set()
    anyio.run(run)
