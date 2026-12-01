"""Find retained termination evidence by occurrence time, without a terminal or Jira."""
from datetime import datetime, timezone
import json
import os
import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes.runtime_diagnostics import build_runtime_diagnostics_router


def client(directory):
    app = FastAPI()
    app.include_router(build_runtime_diagnostics_router(directory=directory, port=4457))
    return TestClient(app, base_url="http://127.0.0.1:4457", client=("127.0.0.1", 1234))


def save(directory, name, rows):
    (directory / name).write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf8')


def test_selected_crash_reads_context_before_tail_and_exports_the_same_sanitized_window(tmp_path):
    save(tmp_path, 'supervisor.jsonl', [{"at": "2026-12-01T12:04:00Z", "event": "worker_recovery",
        "workerPid": 31, "exitCode": -1073741819, "reason": "worker exited with code -1073741819"}])
    save(tmp_path, 'worker.jsonl', [{"at": "2026-12-01T12:03:50Z", "event": "runtime_stalled", "pid": 32,
        "frames": [{"file": "C:/Users/private/repo/app/main.py", "line": 23, "function": "handler"}],
        "message": "private-cookie"}] + [{"at": "2026-12-01T12:10:00Z", "event": "worker_checkpoint",
            "pid": 33, "message": "private-cookie" * 80} for _ in range(600)])
    assert (tmp_path / 'worker.jsonl').stat().st_size > 256 * 1024
    with client(tmp_path) as http:
        response = http.get('/api/app/diagnostics?view=incidents')
        state = response.json()
        assert response.status_code == 200 and state['window']['at'].startswith('2026-12-01T12:04:00')
        assert state['incidents'][0]['kind'] == 'abnormal_exit'
        assert {row['event'] for row in state['records']} == {'runtime_stalled', 'worker_recovery'}
        assert 'private' not in response.text and 'app/main.py' in response.text
        download = http.get('/api/app/diagnostics', params={
            'view': 'incidents', 'at': state['window']['at'], 'download': '1'})
        assert 'attachment' in download.headers['content-disposition']
        assert download.json()['records'] == state['records']
        assert 'private' not in download.text


def test_native_fatal_without_stop_is_visible_and_combines_with_supervisor_detection(tmp_path):
    target = tmp_path / 'fatal-worker.log'
    target.write_text('Windows fatal exception: access violation\n'
        '  File "C:/Users/private/repo/app/main.py", line 5 in handler\nsecret body\n', encoding='utf8')
    at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(target, (at, at))
    with client(tmp_path) as http:
        state = http.get('/api/app/diagnostics?view=incidents').json()
        assert state['incidents'][0]['kind'] == 'native_crash'
        assert state['incidents'][0]['timeSource'] == 'file_modified'
        assert 'secret' not in json.dumps(state) and state['records'][0]['event'] == 'fatal_error'
        save(tmp_path, 'supervisor.jsonl', [{"at": "2026-12-01T12:00:04Z", "event": "worker_recovery",
            "workerPid": 7, "exitCode": 3221225477}])
        state = http.get('/api/app/diagnostics?view=incidents').json()
        assert len(state['incidents']) == 1 and state['incidents'][0]['kind'] == 'abnormal_exit'
        assert {row['event'] for row in state['records']} == {'fatal_error', 'worker_recovery'}


def test_missing_stop_is_inferred_only_after_restart_and_uses_last_seen_time(tmp_path):
    rows = [{"at": "2026-12-01T12:00:00Z", "event": "worker_started", "pid": 70},
            {"at": "2026-12-01T12:00:15Z", "event": "worker_checkpoint", "pid": 70}]
    save(tmp_path, 'worker.jsonl', rows)
    with client(tmp_path) as http:
        assert http.get('/api/app/diagnostics?view=incidents').json()['incidents'] == []
        rows += [{"at": "2026-12-01T14:00:00Z", "event": "worker_started", "pid": 71},
                 {"at": "2026-12-01T14:00:01Z", "event": "worker_checkpoint", "pid": 71}]
        save(tmp_path, 'worker.jsonl', rows)
        state = http.get('/api/app/diagnostics?view=incidents').json()
        incident = state['incidents'][0]
        assert incident['kind'] == 'unclean_exit' and incident['timeSource'] == 'last_seen'
        assert incident['at'].startswith('2026-12-01T12:00:15')
        assert incident['detectedAt'].startswith('2026-12-01T14:00:00')
        assert 'exitCode' not in incident  # A missing stop does not prove a native error or exit code.


def test_clean_shutdown_and_current_active_run_are_not_reported_as_abnormal(tmp_path):
    save(tmp_path, 'worker.jsonl', [
        {"at": "2026-12-01T12:00:00Z", "event": "worker_started", "pid": 70},
        {"at": "2026-12-01T12:00:15Z", "event": "worker_checkpoint", "pid": 70},
        {"at": "2026-12-01T12:00:20Z", "event": "worker_stopped", "pid": 70},
        {"at": "2026-12-01T12:00:25Z", "event": "worker_started", "pid": 71}])
    with client(tmp_path) as http:
        incidents = http.get('/api/app/diagnostics?view=incidents').json()['incidents']
        assert all(row['kind'] == 'normal_exit' for row in incidents)


def test_manual_time_validation_caps_and_local_guard(tmp_path):
    save(tmp_path, 'supervisor.jsonl', [{"at": "2026-12-01T12:00:00Z", "event": "worker_recovery",
                                      "exitCode": 9, "workerPid": 2}])
    save(tmp_path, 'worker.jsonl', [{"at": "2026-12-01T12:00:01Z", "event": "worker_checkpoint", "pid": 2}
                                  for _ in range(400)])
    with client(tmp_path) as http:
        state = http.get('/api/app/diagnostics?view=incidents&at=2026-12-01T12:00:00Z').json()
        assert len(state['records']) <= 200 and state['truncated']
        assert any(row['event'] == 'worker_recovery' for row in state['records'])
        assert http.get('/api/app/diagnostics?view=incidents&at=not-a-date').status_code == 400
        assert http.get('/api/app/diagnostics?view=incidents&at=2026-12-01T12:00:00').status_code == 400
        assert http.get('/api/app/diagnostics?view=incidents', headers={'Origin': 'https://foreign.example'}).status_code == 403


def test_finalizer_before_nonzero_exit_does_not_claim_clean_shutdown(tmp_path):
    save(tmp_path, 'worker.jsonl', [{"at": "2026-12-01T12:00:00Z", "event": "worker_stopped", "pid": 8}])
    save(tmp_path, 'supervisor.jsonl', [{"at": "2026-12-01T12:00:01Z", "event": "worker_recovery",
                                      "exitCode": 1, "workerPid": 8}])
    with client(tmp_path) as http:
        state = http.get('/api/app/diagnostics?view=incidents').json()
    assert [row['kind'] for row in state['incidents']] == ['abnormal_exit']


def test_large_safe_stacks_are_bounded_by_bytes_and_keep_the_crash_anchor(tmp_path):
    from app.infra.runtime_incidents import MAX_RESULT_BYTES
    save(tmp_path, 'supervisor.jsonl', [{"at": "2026-12-01T12:00:00Z", "event": "worker_recovery",
                                      "exitCode": 1, "workerPid": 8}])
    frames = [{"file": 'app/' + 'a' * 150 + '.py', "line": 1, "function": 'f' * 80} for _ in range(40)]
    save(tmp_path, 'worker.jsonl', [{"at": "2026-12-01T12:00:01Z", "event": "runtime_stalled", "frames": frames}
                                  for _ in range(140)])
    with client(tmp_path) as http:
        state = http.get('/api/app/diagnostics?view=incidents').json()
    assert state['truncated'] and len(state['records']) < 140
    assert sum(len(json.dumps(row, ensure_ascii=False).encode('utf8')) for row in state['records']) <= MAX_RESULT_BYTES
    assert any(row['event'] == 'worker_recovery' for row in state['records'])


@pytest.mark.parametrize('supervisor_code', [None, 0])
def test_native_shutdown_failure_takes_precedence_over_clean_stop(tmp_path, supervisor_code):
    save(tmp_path, 'worker.jsonl', [{"at": "2026-12-01T12:00:00Z", "event": "worker_stopped", "pid": 8}])
    target = tmp_path / 'fatal-worker.log'
    target.write_text('Windows fatal exception: access violation\n', encoding='utf8')
    at = datetime(2026, 12, 1, 12, 0, 2, tzinfo=timezone.utc).timestamp()
    os.utime(target, (at, at))
    if supervisor_code is not None:
        save(tmp_path, 'supervisor.jsonl', [{"at": "2026-12-01T12:00:03Z", "event": "worker_exit",
                                          "exitCode": supervisor_code, "workerPid": 8}])
    with client(tmp_path) as http:
        state = http.get('/api/app/diagnostics?view=incidents').json()
    assert [row['kind'] for row in state['incidents']] == ['native_crash']
