"""Explicit handoff retires only the configured installation's verified listener owner."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.launcher import instance


def test_failed_graceful_upgrade_uses_verified_stop_instead_of_old_window(monkeypatch):
    calls = []
    monkeypatch.setattr(instance, 'ltm_health', lambda _: {'status':'ok','pid':22})
    monkeypatch.setattr(instance, 'disk_rev', lambda:'new')
    monkeypatch.setattr(instance, 'running_rev', lambda _:'old')
    monkeypatch.setattr(instance, 'quit_existing', lambda *_:False)
    monkeypatch.setattr(instance, 'force_stop_existing', lambda port, env, **kw:calls.append((port,env,kw)) or True,
                        raising=False)
    monkeypatch.setattr(instance, 'open_local', lambda *_args,**_kw:pytest.fail('must not reuse old window'))
    assert instance.signal_existing_instance(SimpleNamespace(app_port=4457,jira_env='prod')) is False
    assert calls == [(4457,'prod',{'expected_pid':22})]


def test_restart_waits_then_retires_verified_instance(monkeypatch):
    calls = []
    monkeypatch.setattr(instance, 'wait_port_free', lambda port:calls.append(('wait',port)) or False)
    monkeypatch.setattr(instance, 'force_stop_existing', lambda port,env:calls.append(('force',port,env)) or True,
                        raising=False)
    assert instance.prepare_restart(SimpleNamespace(app_port=4457,jira_env='prod'))
    assert calls == [('wait',4457),('force',4457,'prod')]


@pytest.mark.parametrize('mutation', ['foreign-image','pid-is-current','multiple-listeners','creation-order'])
def test_process_selection_rejects_unverified_ownership(mutation):
    from app.launcher.instance_process import select_processes
    expected = str(Path('/owned/LakeTaskManager.exe').resolve())
    rows = [{'pid':10,'parent':1,'image':expected,'started':'2026-12-11T01:00:00+00:00'},
            {'pid':22,'parent':10,'image':expected,'started':'2026-12-11T01:01:00+00:00'}]
    snapshot = {'owners':[22],'processes':rows}
    current = 99
    if mutation == 'foreign-image': rows[1]['image'] = '/other/LakeTaskManager.exe'
    if mutation == 'pid-is-current': current = 22
    if mutation == 'multiple-listeners': snapshot['owners'] = [22,33]
    if mutation == 'creation-order': rows[0]['started'] = '2026-12-11T01:02:00+00:00'
    assert select_processes(snapshot,expected,current) == []


def test_process_selection_includes_supervisor_before_worker():
    from app.launcher.instance_process import select_processes
    expected = str(Path('/owned/LakeTaskManager.exe').resolve())
    parent = {'pid':10,'parent':1,'image':expected,'started':'2026-12-11T01:00:00+00:00'}
    worker = {'pid':22,'parent':10,'image':expected,'started':'2026-12-11T01:01:00+00:00'}
    assert select_processes({'owners':[22],'processes':[worker,parent]},expected,99) == [parent,worker]


def test_creation_fence_preserves_microseconds_and_rejects_reused_pid():
    from app.launcher.instance_process import _creation_matches
    row = {'started':'1970-01-01T00:00:00.123456+00:00'}
    assert _creation_matches(116444736001234569, row)
    assert not _creation_matches(116444736001234570, row)


def test_local_identity_requests_ignore_system_http_proxy(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import threading
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            body = json.dumps({'status':'ok','pid':123,'instance':'fixture',
                'resources':{'busy':False,'supported':True}}).encode()
            self.send_response(200); self.send_header('Content-Length',str(len(body)))
            self.end_headers(); self.wfile.write(body)
    server = ThreadingHTTPServer(('127.0.0.1',0), Handler)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    monkeypatch.setattr(instance.urllib.request, '_opener', None)
    monkeypatch.setattr(instance.urllib.request, 'getproxies', lambda:{'http':'http://127.0.0.1:1'})
    monkeypatch.setattr(instance.urllib.request, 'proxy_bypass', lambda *_:False)
    try:
        assert instance.ltm_health(f'http://127.0.0.1:{server.server_port}')['instance'] == 'fixture'
    finally:
        server.shutdown(); server.server_close()
