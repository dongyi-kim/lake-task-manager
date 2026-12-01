"""Keep SDK parsing/catalog/serialization off the UI event loop, in the same process."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import threading
import time

from starlette.responses import JSONResponse

from app.local_mcp.capacity import request_disconnected
from app.local_mcp.worker_lifecycle import WorkerLifecycle, RequestLease, request_lease
from app.infra.work_queue import WorkQueue


parser_admission = ContextVar("ltm_mcp_parser_admission", default=None)


class TransportHost:
    def __init__(self, applications, capacity=16, *, factory=None, quiescent=lambda: True):
        # Eight business workers plus control/SDK headroom. Bound body parsers
        # without letting ordinary work exhaust authentication/health dispatch.
        self.applications = applications
        self._queue = WorkQueue(capacity)
        self._worker = WorkerLifecycle(applications, factory=factory, quiescent=quiescent)
        self.monitor_interval, self.probe_timeout = 1.0, .5

    @property
    def _loop(self):
        generation = self._worker.current
        return generation.loop if self._worker.can_admit(generation) else None

    @property
    def _stop(self):
        return self._worker.current.stop

    def health_snapshot(self):
        return self._worker.snapshot()

    def request_restart(self, expected_generation):
        return self._worker.request_restart(expected_generation)

    def drain_events(self):
        return self._worker.drain_events()

    @asynccontextmanager
    async def lifespan(self):
        self._worker.monitor_interval, self._worker.probe_timeout = self.monitor_interval, self.probe_timeout
        async with self._worker.lifespan():
            yield

    def wrap(self, app, *, dynamic=False):
        async def dispatch(scope, receive, send):
            # Readiness is part of admission: recovery waiters own no slots and
            # allocate no SDK session or body parser before a live owner exists.
            await self._queue.acquire(ready=lambda: self._worker._closing or
                                      self._worker.can_dispatch(self._worker.current))
            if self._worker._closing:
                self._queue.release()
                return await JSONResponse({"error": "MCP is not running", "executed": False},
                                          status_code=503)(scope, receive, send)
            generation = self._worker.current
            loop = generation.loop
            caller = asyncio.get_running_loop()
            lock = threading.Lock()
            started = cancelled = False
            parser_owned = True

            def release_parser():
                nonlocal parser_owned
                with lock:
                    if not parser_owned:
                        return
                    parser_owned = False
                self._queue.release()
            lease = RequestLease(generation)
            disconnected = lease.disconnected
            relays = set()
            disconnect_watch = None

            def mark_disconnected():
                with lock:
                    # ASGI transports can report a normal disconnect as soon as
                    # the final body is delivered. It must not revoke that ACK.
                    if not lease.response_complete:
                        disconnected.set()

            async def outbound(message):
                if disconnected.is_set():
                    return
                await send(message)
                if message.get("type") == "http.response.body" and not message.get("more_body", False):
                    # Latch on the socket's loop, before a completion-triggered
                    # receive() can race the result back to the SDK's loop.
                    with lock:
                        if not disconnected.is_set():
                            lease.response_complete = True

            async def watch_disconnect():
                # Once the complete body is delivered, this is the sole socket
                # reader. SDK receive calls share its result instead of racing it.
                try:
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            mark_disconnected()
                            return message
                        await asyncio.sleep(0)
                except OSError:
                    mark_disconnected()
                    return {"type": "http.disconnect"}

            async def inbound():
                nonlocal disconnect_watch
                if disconnect_watch is not None:
                    return await asyncio.shield(disconnect_watch)
                message = await receive()
                if message["type"] == "http.disconnect":
                    mark_disconnected()
                elif message["type"] == "http.request" and not message.get("more_body", False):
                    disconnect_watch = asyncio.create_task(watch_disconnect())
                return message

            async def relay(fn, *args, receiving=False):
                # ASGI receive/send belong to Uvicorn's loop. Only SDK work moves;
                # no socket, queue, cache, client or authentication session is copied.
                fallback = {"type": "http.disconnect"} if receiving else None
                if disconnected.is_set():
                    return fallback
                future = asyncio.run_coroutine_threadsafe(fn(*args), caller)
                with lock:
                    relays.add(future)
                    abandoned = disconnected.is_set()
                if abandoned:
                    future.cancel()
                try:
                    result = await asyncio.wrap_future(future)
                    if receiving and result.get("type") == "http.disconnect":
                        mark_disconnected()
                    return result
                except OSError:
                    # ASGI servers report closed client sockets from send().
                    # Finish SDK cleanup instead of abandoning its session task.
                    mark_disconnected()
                    return fallback
                except asyncio.CancelledError:
                    if disconnected.is_set():
                        return fallback
                    raise
                finally:
                    with lock:
                        relays.discard(future)

            async def execute():
                nonlocal started
                with lock:
                    if cancelled or disconnected.is_set() or not self._worker.can_dispatch(generation):
                        return False
                    started = True
                generation.last_heartbeat = time.monotonic()  # Actual dispatch proves loop progress.
                task = asyncio.current_task()
                generation.requests.add(task)
                generation.leases.add(lease)
                token = request_disconnected.set(disconnected)
                lease_token = request_lease.set(lease)
                parser_token = parser_admission.set(release_parser)
                try:
                    application = app() if dynamic else app
                    await application(scope, lambda: relay(inbound, receiving=True),
                                      lambda message: relay(outbound, message))
                finally:
                    parser_admission.reset(parser_token)
                    request_lease.reset(lease_token)
                    request_disconnected.reset(token)
                    generation.requests.discard(task)
                    generation.leases.discard(lease)
                    self._worker.finish_request(lease)
                    release_parser()

            try:
                operation = execute()
                try:
                    future = asyncio.run_coroutine_threadsafe(operation, loop)
                except RuntimeError:
                    operation.close()
                    # A recovery can retire the owner between admission and
                    # cross-loop submission. No handler started; retry admission.
                    release_parser()
                    return False
                forwarded = asyncio.wrap_future(future)
                forwarded.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                try:
                    # Let the SDK finish its stateless-session teardown even if
                    # the HTTP caller leaves. Raw cancellation skips that cleanup.
                    accepted = await asyncio.shield(forwarded)
                    if accepted is False:
                        release_parser()
                        return False
                except asyncio.CancelledError:
                    mark_disconnected()
                    with lock:
                        abandoned_relays = tuple(relays)
                        if not started:
                            cancelled = True
                    for pending in abandoned_relays:
                        pending.cancel()
                    if not started:
                        future.cancel()
                    raise
            finally:
                if disconnect_watch is not None:
                    disconnect_watch.cancel()
                    try:
                        await disconnect_watch
                    except asyncio.CancelledError:
                        pass
                with lock:
                    if not started:
                        # A disconnected client must not queue a write for later.
                        cancelled = True
                if not started:
                    release_parser()
        async def bridge(scope, receive, send):
            while await dispatch(scope, receive, send) is False:
                # Retry only a dispatch race: no application or mutation ran.
                pass
        return _Endpoint(bridge)


class _Endpoint:
    # Starlette treats function endpoints as Request -> Response, and objects as ASGI.
    def __init__(self, handler):
        self.handler = handler

    async def __call__(self, scope, receive, send):
        await self.handler(scope, receive, send)
