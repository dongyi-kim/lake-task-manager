"""Collector admission bounds live graphs without losing durable resume checkpoints."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.auth.base import UpstreamBusy
from app.infra.resource_pressure import ResourceBusy, resource_pressure
from tracking.test_backend_manager import Provider, manager


REQUEST = {"startDate": "2026-11-10", "endDate": "2026-11-12"}


class BlockingProvider(Provider):
    def __init__(self):
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def get_json(self, path, params=None):
        if path.endswith("/search"):
            self.entered.set()
            assert self.release.wait(5), "collector was not released"
        return super().get_json(path, params)


def test_burst_queues_without_extra_collectors_and_cancelled_runs_never_start(tmp_path):
    provider = BlockingProvider()
    engine = manager(tmp_path, provider)
    run = engine.create(REQUEST, lightweight=True)
    assert provider.entered.wait(5)
    try:
        queued = [engine.create(REQUEST, lightweight=True) for _ in range(20)]
        assert all(item['status'] == 'queued' for item in queued)
        assert len({id(worker) for worker in engine.workers.values()}) == 1
        for item in queued:
            assert engine.cancel(item['id'], lightweight=True)['status'] == 'cancelled'
        assert engine.resume(run['id'], lightweight=True)['id'] == run['id']
        assert engine.cancel(run['id'], lightweight=True)['status'] == 'cancelled'
    finally:
        provider.release.set()
        final = engine.wait(run['id'], 10)
    assert final['status'] == 'cancelled'
    assert all(engine.status(item['id'])['status'] == 'cancelled' for item in queued)
    assert engine.workers == engine.controls == {}
    assert engine.create(REQUEST, background=False)['status'] == 'complete'


def test_queued_resume_preserves_checkpoint_without_loading_its_full_graph(tmp_path, monkeypatch):
    provider = BlockingProvider()
    provider.release.set()
    provider.fail = True
    engine = manager(tmp_path, provider)
    paused = engine.create(REQUEST, background=False)
    before = engine.store.read(paused['id'])[3]
    provider.fail = False
    provider.release.clear()
    provider.entered.clear()
    live = engine.create(REQUEST, lightweight=True)
    assert provider.entered.wait(5)
    original = engine.store.read
    reads = []
    def record(run_id, **kwargs):
        if run_id == paused['id']:
            reads.append(kwargs)
        return original(run_id, **kwargs)
    monkeypatch.setattr(engine.store, 'read', record)
    try:
        queued = engine.resume(paused['id'], lightweight=True)
        assert queued['status'] == 'queued' and reads == []
        assert original(paused['id'])[3] == before
    finally:
        provider.release.set()
        engine.wait(live['id'], 10)
    resumed = engine.get(paused['id'])
    assert resumed['status'] == 'complete' and resumed['asOf'] == paused['asOf']
    assert resumed['coverage']['issuesTotal'] == resumed['coverage']['issuesComplete'] == 1


def test_worker_setup_failure_pauses_durable_run_and_releases_synchronous_capacity(tmp_path):
    engine = manager(tmp_path, Provider())

    def fail_plan():
        raise RuntimeError("plan unavailable")

    engine.plan_loader = fail_plan
    run = engine.create(REQUEST, background=False)
    assert run["status"] == "paused"
    assert run["coverage"]["complete"] is False
    assert engine.workers == engine.controls == {}
    engine.plan_loader = lambda: {"wbs": []}
    assert engine.resume(run["id"], background=False)["status"] == "complete"


def test_thread_start_failure_keeps_request_queued_and_status_restarts_dispatch(tmp_path, monkeypatch):
    engine = manager(tmp_path, Provider())

    def fail_start(_worker):
        raise RuntimeError("thread unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        run = engine.create(REQUEST, lightweight=True)
        assert run['status'] == 'queued'
    assert run['id'] in engine.controls and not engine.workers
    from tracking.test_automatic_continuation import until, cleanup
    try:
        until(lambda: engine.status(run['id'])['status'] == 'complete')
    finally:
        cleanup(engine, run['id'])


def test_restart_keeps_unfinished_query_checkpoint_and_resume_collects_it(tmp_path):
    provider = Provider()
    provider.fail = True
    engine = manager(tmp_path, provider)
    run = engine.create(REQUEST, background=False)
    _, _, snapshot, checkpoint = engine.store.read(run["id"])
    snapshot["status"] = "running"
    engine.store.save(run["id"], snapshot, checkpoint)
    restarted = manager(tmp_path, provider)
    _, _, recovered, recovered_cp = restarted.store.read(run["id"])
    assert recovered["status"] == "paused"
    assert recovered_cp == checkpoint
    provider.fail = False
    final = restarted.resume(run["id"], background=False)
    assert final["status"] == "complete"
    assert final["summary"]["created"] == final["summary"]["comments"] == 1
    assert restarted.workers == restarted.controls == {}


def test_synchronous_collector_queues_background_work_without_another_graph(tmp_path):
    provider = BlockingProvider()
    engine = manager(tmp_path, provider)
    with ThreadPoolExecutor(max_workers=1) as executor:
        collecting = executor.submit(engine.create, REQUEST, background=False)
        assert provider.entered.wait(5)
        try:
            queued = engine.create(REQUEST, lightweight=True)
            assert queued['status'] == 'queued'
        finally:
            provider.release.set()
        assert collecting.result(10)['status'] == 'complete'
    assert engine.wait(queued['id'], 10)['status'] == 'complete'
    assert engine.workers == engine.controls == {}


def test_resume_does_not_restart_run_that_completed_after_status_probe(tmp_path, monkeypatch):
    provider = Provider()
    engine = manager(tmp_path, provider)
    complete = engine.create(REQUEST, background=False)
    calls = len(provider.calls)
    original_owned_status = engine._owned_status
    probes = []

    def stale_status(run_id):
        snapshot = original_owned_status(run_id)
        probes.append(run_id)
        if len(probes) == 1:
            snapshot["status"] = "running"
        return snapshot

    monkeypatch.setattr(engine, "_owned_status", stale_status)
    resumed = engine.resume(complete["id"], background=False)
    assert resumed["status"] == "complete"
    assert resumed["metrics"]["retries"] == complete["metrics"]["retries"]
    assert len(provider.calls) == calls
    assert len(probes) >= 2
    assert engine.workers == engine.controls == {}


def test_memory_pressure_queues_new_runs_and_resume_without_loading_graphs(tmp_path, monkeypatch):
    provider = Provider()
    provider.fail = True
    engine = manager(tmp_path, provider)
    paused = engine.create(REQUEST, background=False)
    checkpoint = engine.store.read(paused['id'])[3]
    calls = len(provider.calls)
    recovered = threading.Event()
    def pressure():
        if not recovered.is_set():
            raise ResourceBusy('simulated memory pressure')
    monkeypatch.setattr(resource_pressure, 'check', pressure)
    try:
        fresh = engine.create(REQUEST, lightweight=True)
        queued = engine.resume(paused['id'], lightweight=True)
        assert fresh['status'] == queued['status'] == 'queued'
        assert engine.store.read(paused['id'])[3] == checkpoint
        assert len(provider.calls) == calls
    finally:
        provider.fail = False
        recovered.set()
    assert engine.wait(fresh['id'], 10)['status'] == 'complete'
    assert engine.get(paused['id'])['status'] == 'complete'
    assert engine.workers == engine.controls == {}


def test_memory_pressure_pauses_between_comment_pages_and_resume_keeps_completed_page(tmp_path, monkeypatch):
    busy = False

    def pressure():
        if busy:
            raise ResourceBusy("simulated memory pressure")

    monkeypatch.setattr(resource_pressure, "check", pressure)

    class PagedProvider(Provider):
        offsets = []

        def get_json(self, path, params=None):
            result = super().get_json(path, params)
            if path.endswith("/comment"):
                offset = params["startAt"]
                self.offsets.append(offset)
                result.update(total=2, startAt=offset)
                result["comments"][0]["id"] = str(offset + 1)
            return result

    provider = PagedProvider()
    engine = manager(tmp_path, provider)
    save = engine.store.save
    pressured = False

    def save_then_pressure(run_id, snapshot, checkpoint):
        nonlocal busy, pressured
        save(run_id, snapshot, checkpoint)
        if not pressured and len(checkpoint.get("sources", {}).get("P-1", {}).get("commentPages", [])) == 1:
            # Pressure begins between accepted pages, after the first checkpoint
            # is durable, rather than before its admission can finish.
            pressured, busy = True, True

    monkeypatch.setattr(engine.store, "save", save_then_pressure)
    paused = engine.create(REQUEST, background=False, lightweight=True)
    assert paused["status"] == "paused" and paused["coverage"]["complete"] is False
    assert paused["errors"][0]["source"] == "capacity"
    assert paused["errors"][0]["reason"] == "CollectionPressure"
    _, _, _, checkpoint = engine.store.read(paused["id"])
    comments = checkpoint["sources"]["P-1"]
    assert [row["id"] for row in comments["comments"]] == ["1"]
    assert comments["commentsComplete"] is False
    assert provider.offsets == [0]
    busy = False
    resumed = engine.resume(paused["id"], background=False)
    assert resumed["status"] == "complete" and resumed["coverage"]["missing"] == []
    assert resumed["summary"]["created"] == 1
    assert resumed["summary"]["comments"] == 2
    assert provider.offsets == [0, 1]
    assert engine.workers == engine.controls == {}
