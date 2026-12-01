"""Memory pressure queues business work while control tools retain their capacity."""
import asyncio
import threading

import anyio
from mcp import Client
import pytest

from app.infra.resource_pressure import ResourceBusy, resource_pressure


@pytest.mark.parametrize("pressure_stage", ["entry", "dispatch"])
def test_memory_pressure_waits_before_auth_and_preserves_eventual_write_receipt(build_env, monkeypatch, pressure_stage):
    env = build_env()
    busy = False
    pause_dispatch = False
    observed = threading.Event()
    checks = []
    original_auth = env.runtime.authentication.check

    def pressure():
        if busy:
            observed.set()
            raise ResourceBusy("simulated memory pressure")

    def authentication(*args, **kwargs):
        checks.append(args)
        return original_auth(*args, **kwargs)

    for lane in (env.runtime._work_lane, env.runtime._write_lane):
        original = lane.run
        async def dispatch(fn, *, ready=None, original=original):
            nonlocal busy
            if pause_dispatch:
                busy = True
            return await original(fn, ready=ready)
        monkeypatch.setattr(lane, "run", dispatch)
    monkeypatch.setattr(resource_pressure, "check", pressure)
    monkeypatch.setattr(env.runtime.authentication, "check", authentication)

    async def scenario():
        nonlocal busy, pause_dispatch
        async with Client(env.runtime.server) as mcp:
            await mcp.list_tools()
            arguments = {"body": {"type": "Task", "summary": "Memory admission receipt",
                                  "clientMutationId": "memory:create:0001"}}
            for name, body in [("create_task", arguments), ("search_issues", {"jql": "project = DL"})]:
                baseline_calls, baseline_checks = len(env.calls), len(checks)
                observed.clear()
                busy = pressure_stage == "entry"
                pause_dispatch = pressure_stage == "dispatch"
                pending = asyncio.create_task(mcp.call_tool(name, body))
                try:
                    with anyio.fail_after(3):
                        while not observed.is_set():
                            await anyio.sleep(.005)
                    assert not pending.done()
                    assert len(checks) == baseline_checks and len(env.calls) == baseline_calls
                    assert env.runtime._work_lane.active_count == env.runtime._write_lane.active_count == 0
                    with anyio.fail_after(2):
                        for control in ("get_auth_status", "authenticate", "get_mcp_health", "get_content_guide"):
                            assert not (await mcp.call_tool(control, {})).is_error
                    assert not pending.done()
                finally:
                    busy = pause_dispatch = False
                result = await asyncio.wait_for(pending, 5)
                assert not result.is_error
            repeated = await mcp.call_tool("create_task", arguments)
            assert not repeated.is_error
            assert sum(method == "post" and path == "/rest/api/2/issue"
                       for method, path, _ in env.calls) == 1

    anyio.run(scenario)
