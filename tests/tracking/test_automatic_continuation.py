"""Accepted web collections own retries; users do not have to resume failed pages."""
import threading
import pytest
import time

from app.auth.base import SessionExpired, UpstreamError, UpstreamUnavailable
from tracking.test_backend_manager import Provider, manager
from tracking.test_run_admission import REQUEST


def until(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'automatic collection did not progress'
        time.sleep(.01)


def cleanup(engine, run_id):
    if run_id in engine.controls:
        engine.cancel(run_id, lightweight=True)
    runner = engine._runner
    if runner:
        runner.join(2)
        assert not runner.is_alive()


def test_repeated_outage_auth_and_timeout_retry_only_failed_comment_page(tmp_path):
    class Flaky(Provider):
        def __init__(self):
            super().__init__()
            self.offsets = []
            self.failures = [UpstreamUnavailable('offline'), SessionExpired('expired'),
                             TimeoutError('slow'), UpstreamError(502, '/comment')]

        def get_json(self, path, params=None):
            if not path.endswith('/comment'):
                return super().get_json(path, params)
            offset = params['startAt']
            self.calls.append((path, dict(params)))
            self.offsets.append(offset)
            if offset == 1 and self.failures:
                raise self.failures.pop(0)
            return {'startAt': offset, 'total': 2, 'comments': [{'id': str(offset + 1),
                'body': 'retained-' + str(offset), 'created': '2026-11-11T10:00:00+0900', 'author': {'name': 'a'}}]}

    provider = Flaky()
    engine = manager(tmp_path, provider)
    engine.retry_delay = lambda attempt: .01
    probes = []
    engine.client.proactive_auth_probe = lambda **kwargs: probes.append(kwargs)
    run_id = engine.create(REQUEST, lightweight=True)['id']
    try:
        until(lambda: engine.status(run_id)['status'] == 'complete')
        result = engine.get(run_id)
        assert provider.offsets == [0, 1, 1, 1, 1, 1]
        assert result['summary']['comments'] == 2
        assert result['metrics']['retries'] == 4
        assert len(probes) == 1  # A 502 is not an authentication failure.
        assert result['coverage']['complete'] is True
    finally:
        cleanup(engine, run_id)


def test_retry_backoff_yields_to_other_jobs_and_cancellation_wakes_queue(tmp_path):
    engine = manager(tmp_path, Provider())
    engine.retry_delay = lambda attempt: 30
    first_failure = threading.Event()
    def plan():
        if not first_failure.is_set():
            first_failure.set()
            raise RuntimeError('temporary setup error')
        return {'wbs': []}
    engine.plan_loader = plan
    first = engine.create(REQUEST, lightweight=True)['id']
    try:
        assert first_failure.wait(2)
        until(lambda: engine.status(first).get('retry', {}).get('attempt') == 1)
        waiting = engine.status(first)
        assert waiting['status'] == 'running' and waiting['retry']['reason'] == 'RuntimeError'
        second = engine.create(REQUEST, lightweight=True)['id']
        until(lambda: engine.status(second)['status'] == 'complete')
        assert engine.status(first)['status'] == 'running'
        assert len({id(worker) for worker in engine.workers.values()}) == 1
        assert engine.cancel(first, lightweight=True)['status'] == 'cancelled'
        until(lambda: not engine.controls)
    finally:
        cleanup(engine, first)


@pytest.mark.parametrize('legacy', [False, True])
def test_restart_reschedules_accepted_job_without_manual_resume(tmp_path, monkeypatch, legacy):
    original = manager(tmp_path, Provider())
    monkeypatch.setattr(original, '_start', lambda *args, **kwargs: None)
    run = original.create(REQUEST, lightweight=True)
    if legacy:
        with original.store.connect() as db:
            db.execute("UPDATE runs SET status_snapshot=json_remove(status_snapshot,'$.autoContinue') WHERE id=?", (run['id'],))
    # A new process owns no old collector; it has only the accepted SQLite row.
    restarted = manager(tmp_path, Provider())
    try:
        until(lambda: restarted.status(run['id'])['status'] == 'complete')
        assert restarted.get(run['id'])['asOf'] == run['asOf']
    finally:
        cleanup(restarted, run['id'])


def test_account_change_waits_without_collecting_under_other_owner(tmp_path):
    provider = Provider()
    engine = manager(tmp_path, provider)
    engine.retry_delay = lambda attempt: .02
    actual_owner = ['owner']
    change_owner = threading.Event()
    engine.client.current_user_for_authorization = lambda: {'id': actual_owner[0]}
    def plan():
        assert change_owner.wait(2)
        actual_owner[0] = 'other'
        return {'wbs': []}
    engine.plan_loader = plan
    run_id = engine.create(REQUEST, lightweight=True)['id']
    change_owner.set()
    try:
        until(lambda: engine.store.status(run_id)[2].get('retry', {}).get('attempt', 0) >= 2)
        assert provider.calls == []
        assert engine.store.status(run_id)[2]['status'] == 'running'
        actual_owner[0] = 'owner'
        engine.plan_loader = lambda: {'wbs': []}
        until(lambda: engine.status(run_id)['status'] == 'complete')
    finally:
        actual_owner[0] = 'owner'
        cleanup(engine, run_id)


def test_oversized_comment_page_shrinks_automatically_without_skipping_rows(tmp_path, monkeypatch):
    from app.tracking import limits
    monkeypatch.setattr(limits, 'MAX_SOURCE_BYTES', 4096)
    class LargePages(Provider):
        def __init__(self):
            super().__init__()
            self.pages = []
        def get_json(self, path, params=None):
            if not path.endswith('/comment'):
                return super().get_json(path, params)
            offset, size = params['startAt'], params['maxResults']
            self.pages.append((offset, size))
            return {'startAt': offset, 'total': 10, 'comments': [{'id': str(index), 'body': 'x' * 1000,
                'created': '2026-11-11T10:00:00+0900', 'author': {'name': 'a'}}
                for index in range(offset, min(10, offset + size))]}
    provider = LargePages()
    engine = manager(tmp_path, provider)
    engine.retry_delay = lambda attempt: .01
    run_id = engine.create(REQUEST, lightweight=True)['id']
    try:
        until(lambda: engine.status(run_id)['status'] == 'complete')
        assert engine.get(run_id)['summary']['comments'] == 10
        assert provider.pages[:4] == [(0, 25), (0, 12), (0, 6), (0, 3)]
        assert [offset for offset, _ in provider.pages[3:]] == [0, 3, 6, 9]
    finally:
        cleanup(engine, run_id)


def test_changed_comment_total_restarts_only_affected_pages_and_finishes(tmp_path):
    class Changed(Provider):
        def __init__(self):
            super().__init__()
            self.offsets, self.changed = [], False
        def get_json(self, path, params=None):
            if not path.endswith('/comment'):
                return super().get_json(path, params)
            offset = params['startAt']
            self.offsets.append(offset)
            if offset:
                self.changed = True
            return {'startAt': offset, 'total': 3 if self.changed else 2,
                    'comments': [{'id': str(offset + 1), 'body': 'body',
                      'created': '2026-11-11T10:00:00+0900', 'author': {'name': 'a'}}]}
    provider = Changed()
    engine = manager(tmp_path, provider)
    engine.retry_delay = lambda attempt: .01
    run_id = engine.create(REQUEST, lightweight=True)['id']
    try:
        until(lambda: engine.status(run_id)['status'] == 'complete')
        assert provider.offsets == [0, 1, 0, 1, 2]
        assert engine.get(run_id)['summary']['comments'] == 3
    finally:
        cleanup(engine, run_id)


@pytest.mark.parametrize('oversized', [False, True])
def test_pre_metadata_schema_jobs_keep_automatic_continuation(tmp_path, monkeypatch, oversized):
    from app.tracking import limits
    from app.tracking.storage import TrackingStore, encode
    from tracking.test_long_range_safety import legacy_database
    payload = encode({'id': 'legacy', 'status': 'paused', 'request': {}, 'coverage': {}, 'metrics': {}})
    if oversized:
        monkeypatch.setattr(limits, 'MAX_SNAPSHOT_BYTES', 100)
        payload = 'opaque-legacy-data' * 100
    path = tmp_path / 'legacy.sqlite3'
    legacy_database(path, payload)
    store = TrackingStore(path)
    assert store.pending('scope') == ['legacy']
