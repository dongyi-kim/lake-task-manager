"""Pressure and retained-payload limits apply before SDK graph allocation, with control reserve."""
import asyncio
import json
import threading

import anyio
import httpx2
import pytest

from app.infra.resource_pressure import ResourceBusy, resource_pressure


@pytest.mark.parametrize("invalid,status", [("token", 401), ("origin", 403), ("disabled", 503)])
def test_security_is_checked_before_spooling_or_waiting_for_memory(build_env, monkeypatch, invalid, status):
    env = build_env()
    seen = []
    def pressure():
        raise ResourceBusy("low memory")
    monkeypatch.setattr(resource_pressure, "check", pressure)
    request_headers = headers(env)
    if invalid == "token":
        request_headers["Authorization"] = "Bearer invalid"
    elif invalid == "origin":
        request_headers["Origin"] = "https://foreign.example"
    else:
        env.runtime.credentials.configure(False)

    async def scenario():
        async def content():
            seen.append("read")
            yield b'x' * (128 * 1024)
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457") as http:
                result = await asyncio.wait_for(http.post("/mcp", headers=request_headers, content=content()), 1)
                assert result.status_code == status
                assert not seen
    anyio.run(scenario)


def headers(env):
    return {"Authorization": "Bearer " + env.runtime.credentials.token(),
            "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}


async def until(predicate, timeout=5):
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(.01)


def test_pressure_keeps_large_calls_outside_sdk_and_control_remains_available(build_env, monkeypatch):
    env = build_env()
    busy = True
    checked = threading.Event()
    calls = []

    def pressure():
        if busy:
            checked.set()
            raise ResourceBusy("test low available memory")

    def payload_echo(text: str) -> dict:
        calls.append(len(text))
        return {"size": len(text)}

    env.runtime.register(payload_echo, read_only=True, output_type=dict)
    monkeypatch.setattr(resource_pressure, "check", pressure)

    async def scenario():
        nonlocal busy
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers=headers(env)) as http:
                def request(index, name="payload_echo", arguments=None):
                    return http.post("/mcp", json={"jsonrpc": "2.0", "id": index, "method": "tools/call",
                        "params": {"name": name, "arguments": {"text": "x" * (128 * 1024)} if arguments is None else arguments}})
                tasks = [asyncio.create_task(request(index)) for index in range(24)]
                try:
                    await until(checked.is_set)
                    with anyio.fail_after(2):
                        control = await request("health", "get_mcp_health", {})
                    assert control.status_code == 200 and not control.json()["result"].get("isError")
                    await until(lambda: all(not task.done() for task in tasks))
                    generation = env.runtime.transport_host._worker.current
                    # A bounded control parse may still be cleaning up. Business
                    # kwargs must not exist inside the SDK while pressure holds.
                    await until(lambda: len(generation.requests) <= 1)
                    assert calls == []
                    for task in tasks[1:]:
                        task.cancel()
                    await asyncio.gather(*tasks[1:], return_exceptions=True)
                    busy = False
                    result = await asyncio.wait_for(tasks[0], 5)
                    assert result.status_code == 200 and not result.json()["result"].get("isError")
                    assert calls == [128 * 1024]
                finally:
                    busy = False
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await until(lambda: not env.runtime.transport_host._worker.current.requests)

    anyio.run(scenario)


def test_retained_large_payloads_are_bounded_even_after_parser_handoff(build_env):
    env = build_env()
    release = threading.Event()
    entered = []

    def held_payload(text: str) -> dict:
        entered.append(len(text))
        assert release.wait(10)
        return {"size": len(text)}

    env.runtime.register(held_payload, read_only=True, output_type=dict)

    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers=headers(env)) as http:
                tasks = [asyncio.create_task(http.post("/mcp", json={"jsonrpc": "2.0", "id": index,
                    "method": "tools/call", "params": {"name": "held_payload", "arguments": {
                    "text": "x" * (3 * 1024 * 1024)}}})) for index in range(12)]
                try:
                    await until(lambda: len(entered) == 8)
                    host = env.runtime.transport_host
                    # Observe every submitted body at admission before measuring;
                    # a fixed delay can hide overflow on a slower runner.
                    await until(lambda: host._payloads.active + host._payloads.waiting == 12)
                    assert host._payloads.active == 10 and host._payloads.waiting == 2
                    assert 30 * 1024 * 1024 < host._payloads.bytes <= 32 * 1024 * 1024
                    assert len(host._worker.current.requests) <= 10
                    with anyio.fail_after(2):
                        health = await http.post("/mcp", json={"jsonrpc": "2.0", "id": "health",
                            "method": "tools/call", "params": {"name": "get_mcp_health", "arguments": {}}})
                    assert health.status_code == 200
                finally:
                    release.set()
                    results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
                assert all(row.status_code == 200 and not row.json()["result"].get("isError") for row in results)
                assert entered == [3 * 1024 * 1024] * 12

    anyio.run(scenario)


def test_saturated_read_payloads_leave_reserved_admission_for_large_save(build_env):
    env, release, entered = build_env(), threading.Event(), []
    def held_read(index: int) -> dict:
        entered.append(index)
        assert release.wait(10)
        return {"index": index}
    def save_text(text: str) -> dict:
        return {"size": len(text)}
    env.runtime.register(held_read, read_only=True, output_type=dict)
    env.runtime.register(save_text, read_only=False, output_type=dict)

    async def scenario():
        async with env.app.router.lifespan_context(env.app):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app),
                    base_url="http://127.0.0.1:4457", headers=headers(env)) as http:
                reads = [asyncio.create_task(http.post('/mcp', json={"jsonrpc": "2.0", "id": index,
                    "method": "tools/call", "params": {"name": "held_read", "arguments": {"index": index}}}))
                    for index in range(16)]
                try:
                    await until(lambda: env.runtime.transport_host._payloads.active == 16 and len(entered) == 8)
                    # Tool name follows a large argument; priority must not depend
                    # on JSON member order or strings resembling an envelope.
                    text = '{"params":{"name":"held_read"}}' + 'x' * 131072
                    result = await asyncio.wait_for(http.post('/mcp', json={"jsonrpc": "2.0", "id": "save",
                        "params": {"arguments": {"text": text}, "name": "save_text"}, "method": "tools/call"}), 3)
                    assert result.status_code == 200 and not result.json()["result"].get("isError")
                    assert not any(task.done() for task in reads)
                finally:
                    release.set()
                    await asyncio.wait_for(asyncio.gather(*reads), 10)
    anyio.run(scenario)


@pytest.mark.parametrize("chunked_control", [False, True])
def test_slow_spooling_bounds_body_intake_and_leaves_small_control_capacity(monkeypatch, chunked_control):
    from fastapi import FastAPI
    from app.local_mcp.payload_admission import BufferedRequest
    from app.local_mcp.transport_host import TransportHost
    host, release, received = TransportHost([FastAPI()]), asyncio.Event(), []
    original = BufferedRequest._io
    async def slow(self, operation, *args):
        if operation.__name__ == "write": await release.wait()
        return await original(self, operation, *args)
    monkeypatch.setattr(BufferedRequest, "_io", slow)
    async def handler(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    async def scenario():
        async with host.lifespan():
            async def request(index, body):
                sent, messages = False, []
                async def receive():
                    nonlocal sent
                    if sent: await asyncio.Future()
                    sent = True
                    received.append(index)
                    return {"type": "http.request", "body": body, "more_body": False}
                async def send(message): messages.append(message)
                headers = [] if index == 'control' and chunked_control else [
                    (b"content-length", str(len(body)).encode())]
                await host.wrap(handler)({"type": "http", "method": "POST", "headers": headers}, receive, send)
                return messages
            tasks = [asyncio.create_task(request(index, b'x' * 131072)) for index in range(12)]
            try:
                await until(lambda: len(received) >= 2 and host._large_intake.waiting == 10)
                assert len(received) == 2, "queued disk writes retained unbudgeted raw chunks"
                result = await asyncio.wait_for(request('control', b'{"jsonrpc":"2.0","id":1,"method":"ping"}'), 1)
                assert result[0]["status"] == 200
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 5)
    anyio.run(scenario)


@pytest.mark.parametrize("stage", ["parser", "worker"])
def test_disconnect_after_payload_admission_never_dispatches_queued_mutation(monkeypatch, stage):
    from fastapi import FastAPI
    from app.local_mcp.transport_host import TransportHost
    host = TransportHost([FastAPI()], capacity=1)
    entered, release, leave = threading.Event(), threading.Event(), asyncio.Event()
    seen = []
    async def handler(scope, receive, send):
        seen.append(scope["method"])
        if scope["method"] == "GET":
            entered.set()
            while not release.is_set(): await asyncio.sleep(.01)
        else:
            await receive()  # This would be a newly parsed/dispatched mutation.

    async def scenario():
        async with host.lifespan():
            first = None
            if stage == "parser":
                first = asyncio.create_task(host.wrap(handler)({"type": "http", "method": "GET"}, None, None))
                await until(entered.is_set)
            else:
                original = host._worker.can_dispatch
                monkeypatch.setattr(host._worker, "can_dispatch", lambda _: False)
            sent = False
            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": b'{}', "more_body": False}
                await leave.wait()
                return {"type": "http.disconnect"}
            second = asyncio.create_task(host.wrap(handler)({"type": "http", "method": "POST"}, receive, None))
            try:
                await until(lambda: host._payloads.active == 1 and host._queue.waiting == 1)
                leave.set()
                await asyncio.sleep(.15)
                if stage == "worker": monkeypatch.setattr(host._worker, "can_dispatch", original)
                release.set()
                await asyncio.wait_for(second, 3)
                assert "POST" not in seen
                assert host._payloads.active == host._payloads.bytes == 0
            finally:
                release.set()
                if stage == "worker": monkeypatch.setattr(host._worker, "can_dispatch", original)
                if not second.done(): second.cancel()
                await asyncio.gather(second, *([first] if first else []), return_exceptions=True)
    anyio.run(scenario)
