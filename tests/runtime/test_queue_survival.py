"""Deterministic irregular waits; no memory exhaustion or real Jira traffic."""
import asyncio

from app.infra.work_queue import WorkQueue
from app.launcher import supervisor


def test_fresh_edit_read_has_capacity_and_worker_priority_independent_of_history():
    import httpx
    from fastapi import FastAPI
    from app.auth.base import PRIO_WRITE, upstream_priority
    from app.infra.request_admission import RequestAdmissionMiddleware
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        app = FastAPI()
        @app.get('/api/history')
        async def history():
            entered.set()
            await release.wait()
            return {'history':True}
        @app.get('/api/ticket/{key}')
        def fresh_item(key: str, fresh: int = 0):
            return {'key':key, 'fresh':fresh, 'priority':upstream_priority()}
        gate = RequestAdmissionMiddleware(app, capacity=1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url='http://test') as client:
            held = asyncio.create_task(client.get('/api/history'))
            await entered.wait()
            try:
                response = await asyncio.wait_for(client.get('/api/ticket/P-1?fresh=1'), 2)
                assert response.json() == {'key':'P-1','fresh':1,'priority':PRIO_WRITE}
                assert not held.done()
            finally:
                release.set()
                await held
    asyncio.run(scenario())


def test_parallel_query_fanout_preserves_foreground_and_background_priority():
    from app.auth.base import PRIO_BACKGROUND, PRIO_USER, PRIO_WRITE, background_upstream, upstream_priority, write_upstream
    from app.jira.jql_scheduling import BoundedQueryScheduler
    scheduler = BoundedQueryScheduler(3)
    def read(_):
        with scheduler.page_scope():
            return upstream_priority()
    with background_upstream():
        assert list(scheduler.run_bounded(range(12), read)) == [PRIO_BACKGROUND] * 12
        with write_upstream():
            assert list(scheduler.run_bounded(range(8), read)) == [PRIO_WRITE] * 8
        assert upstream_priority() == PRIO_BACKGROUND
    assert upstream_priority() == PRIO_USER


def test_durable_tracking_job_does_not_inherit_creator_socket_disconnect(tmp_path):
    import threading
    from app.infra.work_queue import request_cancelled
    from tracking.test_backend_manager import Provider, manager
    class P(Provider):
        seen = []
        def get_json(self, path, params=None):
            self.seen.append(request_cancelled.get())
            return super().get_json(path, params)
    provider = P()
    engine = manager(tmp_path, provider)
    socket_closed = threading.Event()
    token = request_cancelled.set(socket_closed)
    try:
        run = engine.create({'startDate':'2026-11-10','endDate':'2026-11-12'}, lightweight=True)
        socket_closed.set()
    finally:
        request_cancelled.reset(token)
    assert engine.wait(run['id'], 10)['status'] == 'complete'
    assert provider.seen and all(event is None for event in provider.seen)


def test_buffered_disconnect_after_queue_wait_never_dispatches_http_write():
    from app.infra.request_admission import RequestAdmissionMiddleware
    async def scenario():
        calls, received = [], []
        async def app(*_):
            calls.append('write')
        gate = RequestAdmissionMiddleware(app, capacity=1)
        await gate._write_queue.acquire()
        messages = [{'type':'http.request','body':b'{}','more_body':False}, {'type':'http.disconnect'}]
        async def receive():
            message = messages.pop(0)
            received.append(message['type'])
            return message
        async def send(_):
            raise AssertionError('departed connection must not receive a response')
        scope = {'type':'http','path':'/api/write','method':'POST','headers':[]}
        queued = asyncio.create_task(gate(scope, receive, send))
        await asyncio.sleep(.05)
        assert received == []
        gate._write_queue.release()
        await asyncio.wait_for(queued, 2)
        assert received == ['http.request','http.disconnect'] and calls == []
        assert gate._write_queue.active == 0
    asyncio.run(scenario())


def test_queue_preserves_all_jobs_priority_and_cancelled_waiters():
    async def scenario():
        queue = WorkQueue(1)
        await queue.acquire()
        order = []
        async def work(index, priority=0):
            async with queue.slot(priority=priority):
                order.append(index)
                await asyncio.sleep(0)
        background = [asyncio.create_task(work(index, 1)) for index in range(35)]
        foreground = asyncio.create_task(work('write', -1))
        aborted = asyncio.create_task(work('aborted', -1))
        await asyncio.sleep(.02)
        assert queue.waiting == 37 and queue.active == 1
        aborted.cancel()
        try:
            await aborted
        except asyncio.CancelledError:
            pass
        queue.release()
        await asyncio.wait_for(asyncio.gather(*background, foreground), 10)
        assert order == ['write', *range(35)]
        assert queue.active == queue.waiting == 0
    asyncio.run(scenario())


def test_live_process_is_never_killed_only_for_health_delay(tmp_path):
    from runtime.test_supervisor import Clock, Worker
    clock, workers, events = Clock(), [], []
    def factory(*_args):
        worker = Worker(1, lambda: 0 if clock.now >= 3600 else None)
        workers.append(worker)
        return worker
    result = supervisor.run_supervisor(['worker'], cwd=str(tmp_path), env={}, base_url='http://unused',
        worker_factory=factory, clock=clock, sleep=clock.sleep, probe=lambda *_: False,
        record=lambda event, **_: events.append(event), report=lambda _: None)
    assert result == 0 and len(workers) == 1
    assert workers[0].closed == [True]
    assert 'worker_waiting' in events and 'worker_recovery' not in events
