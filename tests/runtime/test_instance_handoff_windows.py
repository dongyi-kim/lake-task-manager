"""Disposable real Windows owner/job handoff; never uses the application's4457port."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from support.paths import REPO_ROOT


pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows process/job ownership')

LISTENER = '''
import socket,subprocess,sys,os,json,time
from pathlib import Path
sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen()
data={'port':sock.getsockname()[1],'worker':os.getpid()}
if len(sys.argv)>2:
    leaf=subprocess.Popen([sys.executable,'-B','-c','import time;time.sleep(90)'])
    data['leaf']=leaf.pid
state=Path(sys.argv[1]);pending=state.with_suffix('.pending')
pending.write_text(json.dumps(data));os.replace(pending,state)
while True:
    connection,_=sock.accept();connection.close()
'''


def _fixture_process(tmp_path, *, owned):
    from app.infra.process_identity import named_launcher_path
    named = named_launcher_path(Path(sys.executable), 'mock')
    if owned and not named.is_file():
        pytest.skip('Existing named development executable required for native owner test')
    state = tmp_path / 'state.json'
    if owned:
        body = ('from app.launcher.supervisor import OwnedWorker\nimport os,time\n'
                f'worker=OwnedWorker([{str(named)!r},"-B","-c",{LISTENER!r},{str(state)!r},"leaf"],'
                f'{str(REPO_ROOT)!r},dict(os.environ),memory_limit=128*1024*1024)\n'
                'while True:time.sleep(1)')
        argv = [str(named), '-B', '-c', body]
    else:
        argv = [sys.executable, '-B', '-c', LISTENER, str(state)]
    log = (tmp_path / 'process.log').open('w', encoding='utf-8')
    process = subprocess.Popen(argv, cwd=REPO_ROOT, env=dict(os.environ), stdout=log, stderr=log,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    return process, state, log


@pytest.mark.parametrize('owned', [True, False], ids=['owned-supervisor-job','foreign-python'])
def test_native_handoff_reaps_owned_tree_and_preserves_foreign_listener(tmp_path, owned):
    import win32api
    import win32event
    from app.launcher.instance_process import force_stop_existing
    process, state, log = _fixture_process(tmp_path, owned=owned)
    handles = []
    try:
        deadline = time.monotonic() + 10
        while not state.exists():
            assert process.poll() is None, (tmp_path / 'process.log').read_text(encoding='utf-8')
            assert time.monotonic() < deadline, 'Fixture listener did not start'
            time.sleep(.02)
        info = json.loads(state.read_text())
        assert info['port'] != 4457
        for key in ['worker'] + (['leaf'] if owned else []):
            handles.append(win32api.OpenProcess(0x100000, False, info[key]))
        stopped = force_stop_existing(info['port'], 'mock', expected_pid=info['worker'])
        if owned:
            assert stopped and process.wait(timeout=5) is not None
            assert all(win32event.WaitForSingleObject(handle,5000)==win32event.WAIT_OBJECT_0 for handle in handles)
        else:
            assert not stopped and process.poll() is None
    finally:
        if process.poll() is None:
            process.terminate(); process.wait(timeout=5)
        for handle in handles:
            win32api.CloseHandle(handle)
        log.close()


@pytest.mark.parametrize('reason', ['identity-changed','port-reassigned'])
def test_all_handles_are_verified_before_any_termination(monkeypatch, reason):
    from app.launcher import instance_process as process_module
    from app.infra.process_identity import named_launcher_path
    image = str(named_launcher_path(Path(sys.executable), 'mock'))
    rows = [{'pid':10,'parent':1,'image':image,'started':'2026-12-11T01:00:00+00:00'},
            {'pid':22,'parent':10,'image':image,'started':'2026-12-11T01:01:00+00:00'}]
    events, snapshots = [], [0]
    def snapshot(_port):
        snapshots[0] += 1
        return {'owners':[33 if reason=='port-reassigned' and snapshots[0]>1 else 22], 'processes':rows}
    class Held:
        def __init__(self, row, _image):
            self.pid = row['pid']
            if reason=='identity-changed' and self.pid==22:
                raise OSError('PID reused')
        def terminate(self): events.append(('terminate',self.pid))
        def close(self): events.append(('closed',self.pid))
    monkeypatch.setattr(process_module, '_windows_snapshot', snapshot)
    monkeypatch.setattr(process_module, '_HeldProcess', Held)
    assert not process_module.force_stop_existing(4458, 'mock', expected_pid=22)
    assert not any(event[0]=='terminate' for event in events)
    assert ('closed',10) in events


def test_supervised_recovery_cannot_force_stop_its_owner(monkeypatch):
    from app.launcher import instance_process
    monkeypatch.setenv('LAKE_SUPERVISED_WORKER','automatic-generation')
    monkeypatch.setattr(instance_process, '_windows_snapshot', lambda *_:pytest.fail('automatic worker attempted force'))
    assert not instance_process.force_stop_existing(4458, 'mock')
