"""Tracking control/status responses stay small while durable evidence stays intact."""
import asyncio
import json
import threading

import anyio
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from app.infra.request_admission import RequestAdmissionMiddleware
from app.routes.tracking import build_tracking_router
from app.tracking import storage
from tracking.test_backend_manager import Provider, manager
from tracking.test_run_admission import BlockingProvider, REQUEST


BASE = "/api/tracking/runs"
HEAVY = "raw-evidence-must-not-be-decoded:" + "z" * 65536


def application(engine):
    app = FastAPI()
    app.include_router(build_tracking_router(get_client=lambda: engine.client, manager=engine))
    return app


def seeded_run(tmp_path):
    engine = manager(tmp_path, Provider())
    run = engine.create(REQUEST, background=False)
    _, _, snapshot, checkpoint = engine.store.read(run["id"])
    snapshot["status"] = "running"
    snapshot["events"][0]["body"] = HEAVY
    snapshot["errors"] = [{"source": "test", "reason": f"reason-{i}"} for i in range(20)]
    checkpoint["raw-marker"] = HEAVY
    engine.store.save(run["id"], snapshot, checkpoint)
    signal = engine.controls[run["id"]] = threading.Event()
    return engine, run["id"], signal


def checkpoint_text(engine, run_id):
    with engine.store.connect() as db:
        return db.execute("SELECT checkpoint FROM runs WHERE id=?", (run_id,)).fetchone()[0]


def assert_small(status, run_id):
    assert status["id"] == run_id
    assert {"status", "request", "createdAt", "updatedAt", "progress", "metrics", "coverage",
            "summary", "resultRevision", "errors"} <= status.keys()
    assert {"stage", "processed", "total"} <= status["progress"].keys()
    assert not {"events", "issues", "tree"} & status.keys()
    assert len(status["errors"]) <= 5
    assert len(json.dumps(status)) < 32768


def test_status_list_and_cancel_skip_full_decode_and_preserve_checkpoint(tmp_path, monkeypatch):
    engine, run_id, signal = seeded_run(tmp_path)
    before = checkpoint_text(engine, run_id)
    decoded = []
    loads = json.loads

    def observe(payload, *args, **kwargs):
        decoded.append(payload.decode() if isinstance(payload, (bytes, bytearray)) else payload)
        return loads(payload, *args, **kwargs)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("status/control path loaded the full run")

    with TestClient(application(engine)) as http, monkeypatch.context() as patch:
        patch.setattr(storage.json, "loads", observe)
        patch.setattr(engine.store, "read", forbidden)
        status = http.get(f"{BASE}/{run_id}/status")
        assert status.status_code == 200
        assert_small(status.json(), run_id)
        listed = http.get(BASE + "?view=status")
        assert listed.status_code == 200
        assert_small(listed.json()["runs"][0], run_id)
        cancelled = http.post(f"{BASE}/{run_id}/cancel?view=status")
        assert cancelled.status_code == 200
        assert_small(cancelled.json(), run_id)
        assert cancelled.json()["status"] == "cancelled"
        assert signal.is_set()
        assert decoded and all(HEAVY not in payload for payload in decoded)

    assert checkpoint_text(engine, run_id) == before
    # Existing full reads retain every byte; compact control responses are additive.
    full = engine.get(run_id)
    assert any(event.get("body") == HEAVY for event in full["events"])


def test_status_control_routes_keep_account_boundary_and_missing_run_contract(tmp_path):
    engine, run_id, signal = seeded_run(tmp_path)
    before = checkpoint_text(engine, run_id)
    engine.client.current_user_for_authorization = lambda: {"id": "another-owner"}
    with TestClient(application(engine)) as http:
        assert http.get(f"{BASE}/{run_id}/status").status_code == 403
        assert http.get(BASE + "?view=status").json()["runs"] == []
        assert http.post(f"{BASE}/{run_id}/cancel?view=status").status_code == 403
        assert http.post(f"{BASE}/{run_id}/resume?view=status").status_code == 403
        assert http.get(f"{BASE}/missing/status").status_code == 404
    assert not signal.is_set()
    assert checkpoint_text(engine, run_id) == before


def test_create_and_resume_status_replies_do_not_project_full_result(tmp_path, monkeypatch):
    provider = BlockingProvider()
    provider.fail = True
    engine = manager(tmp_path, provider)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("compact create/resume projected the full result")

    monkeypatch.setattr(engine, "get", forbidden)
    run_id = None
    with TestClient(application(engine)) as http:
        try:
            created = http.post(BASE + "?view=status", json=REQUEST)
            assert created.status_code == 202
            run_id = created.json()["id"]
            assert_small(created.json(), run_id)
            assert provider.entered.wait(5)
            worker = engine.workers[run_id]
            provider.release.set()
            worker.join(5)
            assert not worker.is_alive()
            assert http.get(f"{BASE}/{run_id}/status").json()["status"] == "paused"

            provider.fail = False
            provider.entered.clear()
            provider.release.clear()
            resumed = http.post(f"{BASE}/{run_id}/resume?view=status")
            assert resumed.status_code == 202
            assert_small(resumed.json(), run_id)
            assert provider.entered.wait(5)
            worker = engine.workers[run_id]
            provider.release.set()
            worker.join(5)
            assert not worker.is_alive()
            assert http.get(f"{BASE}/{run_id}/status").json()["status"] == "complete"
        finally:
            provider.release.set()
            worker = engine.workers.get(run_id)
            if worker:
                worker.join(5)


def test_real_collection_reports_held_discovery_hydration_and_analysis(tmp_path):
    class StagedProvider(Provider):
        def __init__(self):
            super().__init__()
            self.entered = {stage: threading.Event() for stage in ("discovery", "hydration", "analysis")}
            self.release = {stage: threading.Event() for stage in self.entered}

        def get_json(self, path, params=None):
            stage = None
            if path.endswith("/search"):
                stage = "hydration" if (params or {}).get("jql", "").startswith("key in") else "discovery"
            elif path.endswith("/comment"):
                stage = "analysis"
            if stage and not self.entered[stage].is_set():
                self.entered[stage].set()
                assert self.release[stage].wait(5), f"{stage} was not released"
            return super().get_json(path, params)

    provider = StagedProvider()
    engine = manager(tmp_path, provider)
    run_id = None
    with TestClient(application(engine)) as http:
        try:
            response = http.post(BASE + "?view=status", json=REQUEST)
            assert response.status_code == 202
            run_id = response.json()["id"]
            revisions = []
            for stage in ("discovery", "hydration", "analysis"):
                assert provider.entered[stage].wait(5)
                status = http.get(f"{BASE}/{run_id}/status").json()
                assert_small(status, run_id)
                assert status["status"] == "running"
                assert status["progress"]["stage"] == stage
                assert status["progress"]["processed"] == 0
                if stage != "discovery":
                    assert status["progress"]["total"] == 1
                revisions.append(status["resultRevision"])
                provider.release[stage].set()
            worker = engine.workers.get(run_id)
            if worker:
                worker.join(5)
                assert not worker.is_alive()
            final = http.get(f"{BASE}/{run_id}/status").json()
            assert final["status"] == "complete"
            assert final["progress"]["processed"] == final["progress"]["total"] == 1
            assert final["resultRevision"] >= max(revisions)
            assert final["summary"]["comments"] == 1
        finally:
            for release in provider.release.values():
                release.set()
            worker = engine.workers.get(run_id)
            if worker:
                worker.join(5)


def test_status_and_cancel_remain_available_when_business_lane_is_full(tmp_path):
    engine, run_id, signal = seeded_run(tmp_path)
    app = application(engine)
    entered, release = threading.Event(), threading.Event()

    @app.get("/api/hold")
    def hold():
        entered.set()
        assert release.wait(5), "business request was not released"
        return {"ok": True}

    app.add_middleware(RequestAdmissionMiddleware, capacity=1)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as http:
            held = asyncio.create_task(http.get("/api/hold"))
            queued = None
            try:
                with anyio.fail_after(5):
                    while not entered.is_set():
                        await anyio.sleep(.005)
                queued = asyncio.create_task(http.get("/api/hold"))
                await anyio.sleep(.1)
                assert not queued.done()
                with anyio.fail_after(2):
                    response = await http.get(f"{BASE}/{run_id}/status")
                    assert response.status_code == 200
                    assert_small(response.json(), run_id)
                    assert (await http.get(BASE + "?view=status")).status_code == 200
                    cancelled = await http.post(f"{BASE}/{run_id}/cancel?view=status")
                    assert cancelled.status_code == 200
                    assert cancelled.json()["status"] == "cancelled"
                    assert signal.is_set()
                assert not held.done()
            finally:
                release.set()
                await held
                if queued is not None:
                    assert (await queued).status_code == 200

    asyncio.run(scenario())
