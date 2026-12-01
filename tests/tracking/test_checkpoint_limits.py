"""Long-range checkpoints fail closed without sacrificing control or saved pages."""
import json
import sqlite3

import pytest

from app.tracking import limits, storage
from app.tracking.storage import TrackingStore, encode
from tracking.test_backend_manager import Provider, manager
from tracking.test_run_admission import REQUEST


def test_rejected_checkpoint_preserves_last_page_and_metadata_pause_survives_all_readers(tmp_path, monkeypatch):
    engine = manager(tmp_path, Provider())
    run = engine.create(REQUEST, background=False)
    owner, scope, snapshot, checkpoint = engine.store.read(run['id'])
    snapshot['status'] = 'running'
    engine.store.save(run['id'], snapshot, checkpoint)
    before = encode(checkpoint)
    monkeypatch.setattr(limits, 'MAX_CHECKPOINT_BYTES', len(before.encode('utf-8')) + 100)
    with pytest.raises(limits.TrackingLimitReached):
        engine.store.save(run['id'], snapshot, {**checkpoint, 'next-page': 'x' * 2000})
    engine.store.set_state(run['id'], owner, scope, 'paused', [{'source': 'capacity', 'reason': 'TrackingLimitReached'}])
    assert encode(engine.store.read(run['id'])[3]) == before
    assert engine.status(run['id'])['status'] == engine.get(run['id'])['status'] == engine.list()[0]['status'] == 'paused'
    engine.record_summary(run['id'], {'items': [], 'usage': {'totalTokens': 0}})
    assert engine.status(run['id'])['status'] == 'paused'
    assert engine.status(run['id'])['errors'][0]['source'] == 'capacity'
    restarted = TrackingStore(engine.store.path)
    assert restarted.status(run['id'])[2]['status'] == 'paused'
    assert encode(restarted.read(run['id'])[3]) == before


def test_legacy_restart_and_status_do_not_decode_large_report_or_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / 'legacy.sqlite3'
    marker = 'large-legacy-evidence-' + 'x' * 20000
    snapshot = {'id': 'legacy', 'status': 'running', 'request': REQUEST, 'events': [{'body': marker}],
                'metrics': {}, 'summary': {}, 'coverage': {'complete': False}}
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE runs (id TEXT PRIMARY KEY,owner TEXT,scope TEXT,created REAL,snapshot TEXT,checkpoint TEXT)')
        db.execute('INSERT INTO runs VALUES (?,?,?,?,?,?)', ('legacy', 'a', 's', 1, encode(snapshot), encode({'raw': marker})))
    original = json.loads
    decoded = []
    def guarded(value, *args, **kwargs):
        decoded.append(value)
        assert marker not in value
        return original(value, *args, **kwargs)
    monkeypatch.setattr(storage.json, 'loads', guarded)
    store = TrackingStore(path)
    assert store.status('legacy')[2]['status'] == 'paused'
    assert store.recent('a', 's', lightweight=True)[0]['status'] == 'paused'
    assert decoded


def test_oversized_legacy_read_is_refused_before_json_decode_but_status_and_cancel_work(tmp_path, monkeypatch):
    engine = manager(tmp_path, Provider())
    run = engine.create(REQUEST, background=False)
    owner, scope, snapshot, _ = engine.store.read(run['id'])
    snapshot['status'] = 'running'
    engine.store.save_status(run['id'], snapshot)
    with engine.store.connect() as db:
        db.execute('UPDATE runs SET checkpoint=? WHERE id=?', (encode({'raw': 'large-data-' * 1000}), run['id']))
    monkeypatch.setattr(limits, 'MAX_CHECKPOINT_BYTES', 2048)
    original = json.loads
    def guarded(value, *args, **kwargs):
        assert 'large-data-' not in value
        return original(value, *args, **kwargs)
    monkeypatch.setattr(storage.json, 'loads', guarded)
    with pytest.raises(limits.TrackingLimitReached):
        engine.get(run['id'])
    assert engine.status(run['id'])['id'] == run['id']
    assert engine.cancel(run['id'], lightweight=True)['status'] == 'cancelled'


def test_cancel_between_resume_check_and_reservation_never_restarts_collector(tmp_path, monkeypatch):
    engine = manager(tmp_path, Provider())
    run = engine.create(REQUEST, background=False)
    owner, scope, snapshot, checkpoint = engine.store.read(run['id'])
    snapshot['status'] = 'paused'
    engine.store.save(run['id'], snapshot, checkpoint)
    reserve = engine._reserve
    def racing_reserve(run_id):
        engine.cancel(run_id, lightweight=True)
        return reserve(run_id)
    monkeypatch.setattr(engine, '_reserve', racing_reserve)
    monkeypatch.setattr(engine, '_start', lambda *a, **k: pytest.fail('cancelled run restarted'))
    with pytest.raises(ValueError, match='취소'):
        engine.resume(run['id'], lightweight=True)
    assert engine._active_run is None and engine.status(run['id'])['status'] == 'cancelled'


def test_local_memory_pressure_pauses_without_decoding_or_rewriting_checkpoint(tmp_path, monkeypatch):
    from app.auth.base import UpstreamBusy
    from app.tracking import manager as module
    engine = manager(tmp_path, Provider())
    run = engine.create(REQUEST, background=False)
    owner, scope, snapshot, checkpoint = engine.store.read(run['id'])
    snapshot['status'] = 'paused'
    engine.store.save(run['id'], snapshot, checkpoint)
    before = encode(checkpoint)
    original_work = engine._work
    def work_then_pressure(run_id):
        # Admission now waits through pressure. Inject only after the collector
        # starts so this still covers a metadata-only pause mid-collection.
        monkeypatch.setattr(module.resource_pressure, 'check', lambda: (_ for _ in ()).throw(UpstreamBusy('memory pressure')))
        return original_work(run_id)
    monkeypatch.setattr(engine, '_work', work_then_pressure)
    paused = engine.resume(run['id'], background=False, lightweight=True)
    assert paused['status'] == 'paused' and paused['errors'][0]['source'] == 'capacity'
    assert encode(engine.store.read(run['id'])[3]) == before
    assert engine._active_run is None
