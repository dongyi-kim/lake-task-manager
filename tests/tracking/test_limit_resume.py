"""A real collector resumes the last durable page after source-budget rejection."""
import threading

from app.tracking import limits
from tracking.test_backend_manager import Provider, manager
from tracking.test_run_admission import REQUEST
from tracking.test_automatic_continuation import until, cleanup


def test_source_limit_keeps_real_worker_active_and_retries_exact_comment_offset(tmp_path, monkeypatch):
    bodies = ["accepted-first:" + "가" * 100 + ":first-tail",
              "oversized-second:" + "X" * 8192 + ":second-tail"]

    class PagedProvider(Provider):
        def __init__(self):
            super().__init__()
            self.offsets = []
            self.second_entered, self.release_second = threading.Event(), threading.Event()

        def get_json(self, path, params=None):
            if not path.endswith("/comment"):
                return super().get_json(path, params)
            offset = params["startAt"]
            self.offsets.append(offset)
            self.calls.append((path, dict(params)))
            if offset == 1 and not self.second_entered.is_set():
                self.second_entered.set()
                assert self.release_second.wait(5), "oversized page was not released"
            return {"startAt": offset, "total": 2, "maxResults": 1, "comments": [{
                "id": str(offset + 1), "body": bodies[offset],
                "created": "2026-11-11T10:00:00+0900", "author": {"name": "a"}}]}

    def raw_checkpoint(engine, run_id):
        with engine.store.connect() as db:
            return db.execute("SELECT checkpoint FROM runs WHERE id=?", (run_id,)).fetchone()[0]

    monkeypatch.setattr(limits, "MAX_SOURCE_BYTES", 4096)
    provider = PagedProvider()
    engine = manager(tmp_path, provider)
    worker = None
    try:
        run = engine.create(REQUEST, lightweight=True)
        run_id = run["id"]
        assert provider.second_entered.wait(5)
        worker = engine.workers[run_id]
        assert worker.is_alive()
        accepted = raw_checkpoint(engine, run_id)
        checkpoint = engine.store.read(run_id)[3]["sources"]["P-1"]
        assert checkpoint["comments"] == [{"id": "1", "body": bodies[0],
            "created": "2026-11-11T10:00:00+0900", "author": {"name": "a"}}]
        assert checkpoint["commentPages"][0]["rowCount"] == 1
        assert checkpoint["commentsComplete"] is False

        provider.release_second.set()
        until(lambda: engine.status(run_id).get('retry', {}).get('reason') == 'TrackingLimitReached')
        paused = engine.status(run_id)
        assert paused["status"] == "running" and paused["coverage"]["complete"] is False
        assert paused["errors"][0]["source"] == "capacity"
        assert paused["errors"][0]["reason"] == "TrackingLimitReached"
        assert worker.is_alive() and engine._active_run is None
        assert raw_checkpoint(engine, run_id) == accepted
        assert provider.offsets[0] == 0 and set(provider.offsets[1:]) == {1}
        monkeypatch.setattr(limits, "MAX_SOURCE_BYTES", 16384)
        until(lambda: engine.status(run_id)['status'] == 'complete')
        complete = engine.get(run_id)
        assert complete["id"] == run_id and complete["asOf"] == paused["asOf"]
        assert complete["status"] == "complete" and complete["coverage"]["complete"] is True
        comments = sorted((event for event in complete["events"] if event["kind"] == "comment"),
                          key=lambda event: event["commentId"])
        assert [event["commentId"] for event in comments] == ["1", "2"]
        assert [event["body"] for event in comments] == bodies
        assert complete["summary"]["comments"] == 2
        retained = engine.store.read(run_id)[3]["sources"]["P-1"]
        assert [row["body"] for row in retained["comments"]] == bodies
        assert retained["commentsComplete"] is True
        assert [page["rowCount"] for page in retained["commentPages"]] == [1, 1]
        assert provider.offsets.count(0) == 1 and set(provider.offsets[1:]) == {1}
        worker.join(2)
        assert engine.workers == engine.controls == {} and engine._active_run is None
    finally:
        provider.release_second.set()
        if worker:
            cleanup(engine, run_id)
