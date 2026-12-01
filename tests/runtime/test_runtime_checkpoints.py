"""A killed process cannot run finally; its last checkpoint must survive restart."""
import asyncio
import json
import os
from pathlib import Path
import sys

from fastapi import FastAPI

from app.infra.runtime_diagnostics import install_runtime_monitor
from app.launcher.supervisor import OwnedWorker
from runtime.test_runtime_incidents import client


def test_runtime_monitor_records_start_and_periodic_checkpoint_before_clean_stop(tmp_path):
    host = type('Host', (), {'_loop': None, 'drain_events': lambda _: []})()
    app = FastAPI()
    install_runtime_monitor(app, directory=tmp_path, mcp_host=host,
                            components=lambda: {'healthy': True}, revision='fixture')
    async def run():
        async with app.router.lifespan_context(app):
            await asyncio.sleep(.05)
        rows = [json.loads(line) for line in (tmp_path/'worker.jsonl').read_text().splitlines()]
        assert rows[0]['event'] == 'worker_started'
        assert any(row['event'] == 'worker_checkpoint' and row['uptimeSeconds'] >= 0 for row in rows)
        assert rows[-1]['event'] == 'worker_stopped'
    asyncio.run(run())


def test_owned_child_killed_without_finally_is_findable_after_restart(tmp_path):
    program = '''
import asyncio,os,sys
from pathlib import Path
from fastapi import FastAPI
from app.infra.runtime_diagnostics import install_runtime_monitor
app=FastAPI()
host=type('Host',(),{'_loop':None,'drain_events':lambda _:[]})()
install_runtime_monitor(app,directory=Path(sys.argv[1]),mcp_host=host,
                        components=lambda:{'healthy':True},revision='fixture')
async def run():
 async with app.router.lifespan_context(app):
  await asyncio.sleep(.1)
  Path(sys.argv[1],'ready').write_text(str(os.getpid()))
  await asyncio.sleep(60)
asyncio.run(run())
'''
    repo = Path(__file__).resolve().parents[2]
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'LAKE_CACHE_DIR': str(tmp_path/'cache')}
    child = OwnedWorker([sys.executable, '-B', '-c', program, str(tmp_path)], cwd=str(repo), env=env)
    try:
        import time
        deadline = time.monotonic() + 10
        while not (tmp_path/'ready').exists():
            assert child.poll() is None, 'owned child exited before readiness'
            assert time.monotonic() < deadline
            time.sleep(.01)
        actual_pid = int((tmp_path/'ready').read_text())
        assert child.owns_pid(actual_pid)  # Windows venv redirectors can have another PID.
    finally:
        child.close()  # Kill only this owned process tree, without worker finalizers.
    from app.infra.runtime_diagnostics import RuntimeLog
    log = RuntimeLog(tmp_path, 'worker')
    log.record('worker_started')
    log.close()
    with client(tmp_path) as http:
        state = http.get('/api/app/diagnostics?view=incidents').json()
    incident = next(row for row in state['incidents'] if row['kind'] == 'unclean_exit')
    assert incident['pid'] == actual_pid and incident['timeSource'] == 'last_seen'
    assert any(row['event'] == 'worker_checkpoint' and row['pid'] == actual_pid for row in state['records'])
