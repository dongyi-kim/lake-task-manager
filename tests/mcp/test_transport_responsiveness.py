"""SDK work, admission and disconnects must not block the UI's event loop."""

import asyncio
import json
import threading

import httpx2
from fastapi import FastAPI
import pytest

from app.local_mcp.transport_host import TransportHost
from app.infra.work_queue import WorkQueue


async def session_tasks(runtime):
    host = runtime.transport_host
    generation = host._worker.current
    server = runtime.server
    # _loop is a strict heartbeat/admission projection, not ownership of the
    # running SDK loop. A delayed heartbeat must not prevent inspecting cleanup.
    assert generation is not None, host.health_snapshot()
    loop = generation.loop
    assert loop is not None and loop.is_running(), host.health_snapshot()
    assert generation.thread.is_alive() and not generation.finished.done(), host.health_snapshot()
    async def inspect():
        assert host._worker.current is generation and runtime.server is server
        return len(server.session_manager._task_group._tasks)
    inspection = inspect()
    try:
        future = asyncio.run_coroutine_threadsafe(inspection, loop)
    except RuntimeError:
        inspection.close()
        raise
    return await asyncio.wait_for(asyncio.wrap_future(future), 2)


def test_blocked_sdk_catalog_does_not_block_ui_or_queue_cancelled_requests(build_env):
    env = build_env()
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = env.runtime.server.list_tools

    async def blocked_catalog():
        calls.append("catalog")
        entered.set()
        assert release.wait(5), "UI could not release the MCP catalog"
        return await original()

    env.runtime.server.list_tools = blocked_catalog
    env.runtime.transport_host._queue = WorkQueue(2)

    @env.app.get("/health/live")
    async def health():
        return {"status": "ok"}

    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers={
                    "Authorization": "Bearer " + env.runtime.credentials.token(),
                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}) as http:
                def request(index):
                    return http.post("/mcp", json={"jsonrpc": "2.0", "id": index, "method": "tools/list"})
                first = asyncio.create_task(request(1))
                pending = queued = None
                try:
                    assert await asyncio.to_thread(entered.wait, 2)
                    for _ in range(3):
                        response = await asyncio.wait_for(http.get("/health/live"), .5)
                        assert response.json() == {"status": "ok"}
                    pending = asyncio.create_task(request(2))
                    async def wait_for(predicate):
                        while not predicate():
                            await asyncio.sleep(.005)
                    await asyncio.wait_for(wait_for(lambda: env.runtime.transport_host._queue.active == 2), 2)
                    queued = asyncio.create_task(request(3))
                    await asyncio.wait_for(wait_for(lambda: env.runtime.transport_host._queue.waiting == 1), 2)
                    assert not queued.done() and calls == ["catalog"]
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                finally:
                    release.set()
                    await first
                assert (await asyncio.wait_for(queued, 5)).status_code == 200
                assert calls == ["catalog", "catalog"]  # Cancelled second dispatch never runs.
                assert (await request(4)).status_code == 200
                assert calls == ["catalog"] * 3
        assert env.runtime.transport_host._loop is None

    asyncio.run(scenario())


def test_transport_releases_admission_after_handler_error_and_lifespan_reentry():
    child, seen = FastAPI(), []
    host = TransportHost([child], capacity=1)

    async def broken(scope, receive, send):
        seen.append(threading.current_thread().name)
        raise ValueError("handler failed")

    async def scenario():
        for _ in range(2):
            async with host.lifespan():
                for _ in range(2):
                    with pytest.raises(ValueError, match="handler failed"):
                        await host.wrap(broken)({"type": "http"}, None, None)
            assert host._loop is None
    asyncio.run(scenario())
    assert seen == ["ltm-mcp-transport"] * 4


def test_default_transport_queues_flood_before_body_parsing_and_cancels_waiters():
    host = TransportHost([FastAPI()])
    release = threading.Event()
    started, received = [], []

    async def handler(scope, receive, send):
        started.append(1)
        await receive()
        while not release.is_set():
            await asyncio.sleep(.005)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def scenario():
        async with host.lifespan():
            async def request():
                messages = []
                consumed = False
                async def receive():
                    nonlocal consumed
                    if consumed:
                        await asyncio.Future()  # Live socket until the response finishes.
                    consumed = True
                    received.append(1)
                    return {"type": "http.request", "body": b"", "more_body": False}
                async def send(message):
                    messages.append(message)
                await host.wrap(handler)({"type": "http", "method": "POST"}, receive, send)
                return messages
            running = [asyncio.create_task(request()) for _ in range(116)]
            try:
                async def await_queued():
                    while len(started) != 16 or host._payloads.waiting != 100:
                        await asyncio.sleep(.005)
                await asyncio.wait_for(await_queued(), 3)
                # Every input is accepted, but only admitted bodies reach the SDK.
                assert len(received) == 116
                assert len(started) == host._queue.active == host._payloads.active == 16
                assert not any(task.done() for task in running)
                running[-1].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await running[-1]
                assert host._payloads.waiting == 99
            finally:
                release.set()
            responses = await asyncio.wait_for(asyncio.gather(*running[:-1]), 10)
            assert all(response[0]["status"] == 200 for response in responses)
            assert len(started) == 115 and len(received) == 116
            assert host._payloads.active == host._payloads.waiting == host._payloads.bytes == 0
            assert host._queue.active == host._queue.waiting == 0
            assert (await request())[0]["status"] == 200
    asyncio.run(scenario())


@pytest.mark.parametrize("read_only", [True, False])
def test_cancelled_http_requests_finish_work_once_and_release_sdk_sessions(build_env, read_only):
    env = build_env()
    entered, release = threading.Event(), threading.Event()
    completed = []

    def held_operation(index: int) -> dict:
        entered.set()
        assert release.wait(5)
        completed.append(index)
        return {"index": index}

    env.runtime.register(held_operation, read_only=read_only, output_type=dict)

    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers={
                    "Authorization": "Bearer " + env.runtime.credentials.token(),
                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}) as http:
                assert await session_tasks(env.runtime) == 0
                for index in range(4):
                    entered.clear(); release.clear()
                    call = asyncio.create_task(http.post("/mcp", json={"jsonrpc": "2.0", "id": index,
                        "method": "tools/call", "params": {"name": "held_operation", "arguments": {"index": index}}}))
                    try:
                        assert await asyncio.to_thread(entered.wait, 2)
                        call.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await call
                    finally:
                        release.set()
                    for _ in range(100):
                        if await session_tasks(env.runtime) == 0:
                            break
                        await asyncio.sleep(.01)
                    assert await session_tasks(env.runtime) == 0
                    assert completed == list(range(index + 1))
    asyncio.run(scenario())


def test_closed_socket_during_response_does_not_leak_sdk_session(build_env):
    env = build_env()
    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            generation = env.runtime.transport_host._worker.current
            socket_closed = asyncio.Event()
            body_sent = False
            sent = []
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
            scope = {"type": "http", "method": "POST", "path": "/mcp", "root_path": "", "query_string": b"",
                     "scheme": "http", "server": ("127.0.0.1", 4457), "client": ("127.0.0.1", 1234),
                     "headers": [(b"host", b"127.0.0.1:4457"), (b"content-type", b"application/json"),
                                 (b"accept", b"application/json, text/event-stream"),
                                 (b"authorization", ("Bearer " + env.runtime.credentials.token()).encode()),
                                 (b"mcp-protocol-version", b"2025-06-18")]}
            async def receive():
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await socket_closed.wait()
                return {"type": "http.disconnect"}
            async def send(message):
                sent.append(message["type"])
                socket_closed.set()
                raise BrokenPipeError("client left")
            await env.app(scope, receive, send)
            assert body_sent and sent
            for _ in range(100):
                if await session_tasks(env.runtime) == 0:
                    break
                await asyncio.sleep(.01)
            assert await session_tasks(env.runtime) == 0
            assert env.runtime.transport_host._worker.current is generation
            # An empty task set alone must never make a dead/replaced runtime
            # look healthy: the same SDK owner must serve another real request.
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers={
                    "Authorization": "Bearer " + env.runtime.credentials.token(),
                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}) as http:
                response = await asyncio.wait_for(http.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/list"}), 5)
                assert response.status_code == 200
                result = response.json()
                assert result["id"] == 2 and "error" not in result
                assert isinstance(result["result"]["tools"], list)
            assert env.runtime.transport_host._worker.current is generation
            assert await session_tasks(env.runtime) == 0
    asyncio.run(scenario())


def test_actual_socket_disconnect_cancels_queued_sdk_write_and_same_id_writes_once(build_env):
    env = build_env()
    release = threading.Event()
    entered = []

    def held_write(index: int) -> dict:
        entered.append(index)
        assert release.wait(10)
        return {"index": index}

    env.runtime.register(held_write, read_only=False, output_type=dict)

    async def until(predicate):
        async def poll():
            while not predicate():
                await asyncio.sleep(.005)
        await asyncio.wait_for(poll(), 3)

    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers={
                    "Authorization": "Bearer " + env.runtime.credentials.token(),
                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}) as http:
                def rpc(name, arguments, index):
                    return http.post("/mcp", json={"jsonrpc": "2.0", "id": index,
                        "method": "tools/call", "params": {"name": name, "arguments": arguments}})
                blockers = [asyncio.create_task(rpc("held_write", {"index": index}, index)) for index in range(2)]
                disconnected = asyncio.Event()
                arguments = {"body": {"type": "Task", "summary": "Queued disconnected receipt",
                                      "clientMutationId": "disconnect:queued:0001"}}
                body = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                                   "params": {"name": "create_task", "arguments": arguments}}).encode()
                consumed = False
                scope = {"type": "http", "method": "POST", "path": "/mcp", "root_path": "", "query_string": b"",
                         "scheme": "http", "server": ("127.0.0.1", 4457), "client": ("127.0.0.1", 1234),
                         "headers": [(b"host", b"127.0.0.1:4457"), (b"content-type", b"application/json"),
                                     (b"accept", b"application/json, text/event-stream"),
                                     (b"authorization", ("Bearer " + env.runtime.credentials.token()).encode()),
                                     (b"mcp-protocol-version", b"2025-06-18")]}
                async def receive():
                    nonlocal consumed
                    if not consumed:
                        consumed = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    await disconnected.wait()
                    return {"type": "http.disconnect"}
                async def send(message):
                    pass
                queued = None
                try:
                    await until(lambda: len(entered) == 2)
                    queued = asyncio.create_task(env.app(scope, receive, send))
                    await until(lambda: env.runtime.transport_host._write_payloads.waiting == 1)
                    disconnected.set()  # ASGI event, without cancelling the request task.
                    await until(lambda: env.runtime.transport_host._write_payloads.waiting == 0)
                    assert not any(method == "post" for method, _, _ in env.calls)
                    assert env.runtime._write_lane.active_count == 2
                finally:
                    release.set()
                assert all(response.status_code == 200 for response in await asyncio.gather(*blockers))
                await asyncio.wait_for(queued, 3)
                created = await rpc("create_task", arguments, 11)
                repeated = await rpc("create_task", arguments, 12)
                assert created.status_code == repeated.status_code == 200
                first = created.json()["result"]
                assert not first.get("isError")
                assert repeated.json()["result"]["structuredContent"] == first["structuredContent"]
                assert sum(method == "post" and path == "/rest/api/2/issue"
                           for method, path, _ in env.calls) == 1
                await until(lambda: env.runtime._write_lane.quiescent)
                # The write lease is released before the SDK finishes its response
                # task. Observe that separate cleanup instead of racing its final yield.
                async def drained():
                    while await session_tasks(env.runtime):
                        await asyncio.sleep(.005)
                await asyncio.wait_for(drained(), 3)
                assert await session_tasks(env.runtime) == 0
    asyncio.run(scenario())


def test_running_sdk_write_retains_lease_and_receipt_after_http_cancellation(build_env, monkeypatch):
    env = build_env()
    entered, release = threading.Event(), threading.Event()
    original = env.provider._write

    def write(method, path, *args, **kwargs):
        if method == "post" and path == "/rest/api/2/issue":
            entered.set()
            assert release.wait(10)
        return original(method, path, *args, **kwargs)
    monkeypatch.setattr(env.provider, "_write", write)

    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers={
                    "Authorization": "Bearer " + env.runtime.credentials.token(),
                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}) as http:
                arguments = {"body": {"type": "Task", "summary": "Running disconnected receipt",
                                      "clientMutationId": "disconnect:running:0001"}}
                def request(index):
                    return http.post("/mcp", json={"jsonrpc": "2.0", "id": index, "method": "tools/call",
                        "params": {"name": "create_task", "arguments": arguments}})
                pending = asyncio.create_task(request(1))
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    assert env.runtime._write_lane.active_count == 1
                finally:
                    release.set()
                async def drained():
                    while not env.runtime._write_lane.quiescent or await session_tasks(env.runtime):
                        await asyncio.sleep(.005)
                await asyncio.wait_for(drained(), 5)
                first, repeated = await request(2), await request(3)
                assert first.status_code == repeated.status_code == 200
                result = first.json()["result"]
                assert not result.get("isError")
                assert repeated.json()["result"]["structuredContent"] == result["structuredContent"]
                assert sum(method == "post" and path == "/rest/api/2/issue"
                           for method, path, _ in env.calls) == 1
    asyncio.run(scenario())
