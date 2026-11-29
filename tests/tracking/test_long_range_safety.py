"""Large-range admission and old saved runs are checked without a full year workload."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.jira.jql_scheduling import BoundedQueryScheduler
from app.tracking import limits, storage
from app.tracking.source import TrackingSource
from app.tracking.storage import TrackingStore, encode
from tracking.test_backend_manager import Provider, manager


def legacy_database(path, snapshot):
    checkpoint = '{"queries":{},"issues":{},"sources":{},"retained":"original-checkpoint"}'
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY,owner TEXT NOT NULL,scope TEXT NOT NULL,"
                   "created REAL NOT NULL,snapshot TEXT NOT NULL,checkpoint TEXT NOT NULL)")
        db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", ("legacy", "owner", "scope", 1, snapshot, checkpoint))
    return checkpoint


def test_real_past_year_accepts_ten_thousand_candidates_without_collecting_every_page(tmp_path):
    engine = manager(tmp_path, Provider())
    request = engine.validate({"startDate": "2025-01-01", "endDate": "2025-12-31"})
    assert request["startDate"] == "2025-01-01" and request["endDate"] == "2025-12-31"

    class FirstPageProvider:
        supports_parallel = False

        def get_json(self, path, params=None):
            assert path == "/rest/api/2/search"
            assert params["startAt"] == 0 and params["maxResults"] == 100
            return {"startAt": 0, "maxResults": 100, "total": 10_000,
                    "issues": [{"key": f"P-{index}", "fields": {"updated": "2025-12-31"}}
                               for index in range(100)]}

    class PageSaved(Exception):
        pass

    client = SimpleNamespace(provider=FirstPageProvider(), _query_scheduler=BoundedQueryScheduler())
    metrics = {"restRequests": 0, "requestBytes": 0, "responseBytes": 0, "cacheHits": 0}
    source = TrackingSource(client, engine.store, "year", metrics, lambda: None, lambda: None)
    checkpoint, saved = {}, []

    def stop_after_saved_page():
        saved.append(json.loads(encode(checkpoint)))
        raise PageSaved()

    with pytest.raises(PageSaved):
        source.search('project=P AND updated >= "2025-01-01"', "updated", checkpoint,
                      stop_after_saved_page, expand=False, allow_cache=False)
    assert metrics["restRequests"] == 1
    assert len(saved) == 1 and saved[0]["total"] == 10_000
    assert len(saved[0]["issues"]) == saved[0]["pages"][0]["rowCount"] == 100
    assert saved[0]["complete"] is False


@pytest.mark.parametrize("valid_json", [True, False], ids=["valid-json", "opaque-over-budget"])
def test_oversized_legacy_migration_keeps_raw_bytes_without_json_parsing(tmp_path, monkeypatch, valid_json):
    marker = "legacy-over-budget-" + "x" * 2048
    snapshot = encode({"id": "legacy", "status": "running", "events": [{"body": marker}]}) if valid_json else marker
    path = tmp_path / "legacy.sqlite3"
    checkpoint = legacy_database(path, snapshot)
    monkeypatch.setattr(limits, "MAX_SNAPSHOT_BYTES", 512)
    loads = json.loads

    def bounded_decode(value, *args, **kwargs):
        assert marker not in value, "startup decoded an oversized report"
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(storage.json, "loads", bounded_decode)
    store = TrackingStore(path)
    owner, scope, status = store.status("legacy")
    assert (owner, scope) == ("owner", "scope")
    assert status["status"] == "paused" and status["coverage"]["complete"] is False
    assert status["errors"][0]["reason"] == "TrackingLimitReached"
    assert status["errors"][0]["message"]
    assert {"stage", "processed", "total"} <= status["progress"].keys()
    with store.connect() as db:
        assert db.execute("SELECT snapshot,checkpoint FROM runs WHERE id='legacy'").fetchone() == (snapshot, checkpoint)
    assert len(encode(status).encode("utf-8")) < 2048


def test_legacy_status_migration_preserves_scalar_coverage_errors_and_defaults(tmp_path):
    snapshot = {"id": "legacy", "status": "partial", "request": {"startDate": "2025-01-01", "endDate": "2025-12-31"},
                "metrics": {"retries": 2}, "summary": {"comments": 7},
                "coverage": {"complete": False, "queriesComplete": True, "issuesTotal": 10_000,
                             "issuesComplete": 100, "commentsComplete": False, "missing": [{"body": "omit-rich-details"}]},
                "errors": [{"source": "jira", "reason": "SessionExpired", "message": "login", "needLogin": True},
                           *[{"source": "collection", "reason": str(index), "message": "m" * 400}
                             for index in range(7)]]}
    path = tmp_path / "legacy.sqlite3"
    original = encode(snapshot)
    checkpoint = legacy_database(path, original)
    store = TrackingStore(path)
    status = store.status("legacy")[2]
    assert status["status"] == "partial"
    assert status["coverage"] == {"complete": False, "queriesComplete": True, "issuesTotal": 10_000,
                                  "issuesComplete": 100, "commentsComplete": False}
    assert status["errors"][0]["needLogin"] is True
    assert len(status["errors"]) == 5 and len(status["errors"][1]["message"]) == 300
    assert status["progress"]["processed"] == 100 and status["progress"]["total"] == 10_000
    assert status["resultRevision"] == 0
    with store.connect() as db:
        assert db.execute("SELECT snapshot,checkpoint FROM runs WHERE id='legacy'").fetchone() == (original, checkpoint)


def test_full_recent_reports_reject_aggregate_before_decoding(tmp_path, monkeypatch):
    store = TrackingStore(tmp_path / "recent.sqlite3")
    for index in range(2):
        store.insert({"id": str(index), "status": "complete", "events": [{"body": "x" * 400}]}, "owner", "scope")
    monkeypatch.setattr(limits, "MAX_SNAPSHOT_BYTES", 600)

    def forbidden(*_args, **_kwargs):
        pytest.fail("over-budget full recent results were decoded")

    monkeypatch.setattr(storage.json, "loads", forbidden)
    with pytest.raises(limits.TrackingLimitReached):
        store.recent("owner", "scope")
