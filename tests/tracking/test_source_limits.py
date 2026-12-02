"""Collection limits reject a new page without inventing complete evidence."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.auth.base import UpstreamUnavailable
from app.jira.jql_scheduling import BoundedQueryScheduler
from app.tracking import limits
from app.tracking.source import TrackingSource
from app.tracking.storage import TrackingStore, encode


class Provider:
    supports_parallel = False

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get_json(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return deepcopy(self.pages[int((params or {}).get("startAt", 0))])


def reader(tmp_path, provider):
    client = SimpleNamespace(provider=provider, _query_scheduler=BoundedQueryScheduler())
    metrics = {"restRequests": 0, "requestBytes": 0, "responseBytes": 0, "cacheHits": 0}
    return TrackingSource(client, TrackingStore(tmp_path / "tracking.sqlite3"), "test", metrics,
                          lambda: None, lambda: None)


def test_oversized_page_preserves_saved_offset_and_retries_without_truncation(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "MAX_SOURCE_BYTES", 600)
    provider = Provider({
        0: {"startAt": 0, "total": 2, "issues": [{"key": "P-1", "fields": {}}]},
        1: {"startAt": 1, "total": 2, "issues": [{"key": "P-2", "fields": {"summary": "X" * 800}}]},
    })
    source, checkpoint, saved = reader(tmp_path, provider), {}, []
    with pytest.raises(limits.TrackingLimitReached) as error:
        source.search("project=P", "updated", checkpoint, lambda: saved.append(encode(checkpoint)), expand=False)
    assert isinstance(error.value, UpstreamUnavailable)
    assert [row["key"] for row in checkpoint["issues"]] == ["P-1"]
    assert checkpoint["complete"] is False
    assert len(checkpoint["pages"]) == len(saved) == 1
    assert "P-2" not in saved[0]
    with source.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0

    provider.pages[1]["issues"][0]["fields"]["summary"] = "full accepted text"
    rows = source.search("project=P", "updated", checkpoint, lambda: None, expand=False)
    assert [row["key"] for row in rows] == ["P-1", "P-2"]
    assert rows[1]["fields"]["summary"] == "full accepted text"
    offsets = [params['startAt'] for _, params in provider.calls]
    assert offsets.count(0) == 1 and set(offsets[1:]) == {1}


def test_discovery_limit_rejects_total_before_first_checkpoint_page(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "MAX_CANDIDATES", 2)
    source = reader(tmp_path, Provider({0: {"startAt": 0, "total": 3, "issues": [{"key": "P-1"}]}}))
    checkpoint = {}
    with pytest.raises(limits.TrackingLimitReached):
        source.search("project=P", "updated", checkpoint, lambda: pytest.fail("rejected page was saved"), expand=False)
    assert not checkpoint.get("issues") and not checkpoint.get("complete")


def test_changed_search_total_restarts_affected_query_without_losing_other_sources(tmp_path):
    from app.tracking.source import IncompleteSource
    class Changed(Provider):
        changed = False
        def get_json(self, path, params=None):
            offset = params['startAt']
            if offset:
                self.changed = True
            return {'startAt': offset, 'total': 3 if self.changed else 2,
                    'issues': [{'key': 'P-' + str(offset + 1)}]}
    source = reader(tmp_path, Changed({}))
    source.store.put_source('unrelated', {'history': 'retained'}, 600)
    checkpoint = {'expandSupported': False}
    with pytest.raises(IncompleteSource):
        source.search('project=P', 'updated', checkpoint, lambda: None, expand=False, allow_cache=False)
    rows = source.search('project=P', 'updated', checkpoint, lambda: None, expand=False, allow_cache=False)
    assert [row['key'] for row in rows] == ['P-1', 'P-2', 'P-3']
    assert checkpoint['expandSupported'] is False
    assert source.store.source('unrelated')['data']['history'] == 'retained'


def test_warm_raw_source_limit_is_checked_before_hydration_admission(tmp_path, monkeypatch):
    source = reader(tmp_path, Provider({}))
    source.store.put_source(source.key("rawIssue", ("P-1", "v1")),
                            {"key": "P-1", "fields": {"updated": "v1", "summary": "X" * 800}}, 30)
    monkeypatch.setattr(limits, "MAX_SOURCE_BYTES", 600)
    checkpoints = {}
    with pytest.raises(limits.TrackingLimitReached):
        source.hydrate([{"key": "P-1", "fields": {"updated": "v1"}}], "summary,comment", checkpoints,
                       lambda: pytest.fail("oversized warm source was saved"))
    assert checkpoints == {} and source.client.provider.calls == []


def test_hydration_budget_combines_warm_and_cold_sources_before_saving_page(tmp_path, monkeypatch):
    provider = Provider({0: {"startAt": 0, "total": 1, "issues": [
        {"key": "P-2", "fields": {"updated": "v1", "summary": "B" * 400}}]}})
    source = reader(tmp_path, provider)
    source.store.put_source(source.key("rawIssue", ("P-1", "v1")),
                            {"key": "P-1", "fields": {"updated": "v1", "summary": "A" * 400}}, 30)
    monkeypatch.setattr(limits, "MAX_CHECKPOINT_BYTES", 750)
    checkpoints, saved = {}, []
    with pytest.raises(limits.TrackingLimitReached):
        source.hydrate([{"key": key, "fields": {"updated": "v1"}} for key in ("P-1", "P-2")],
                       "summary,comment", checkpoints, lambda: saved.append(encode(checkpoints)))
    assert saved == []
    assert not checkpoints["hydrate:P-2"].get("issues")
    assert source.store.source(source.key("rawIssue", ("P-2", "v1"))) is None


def test_oversized_comment_page_keeps_prior_comments_and_incomplete_marker(tmp_path, monkeypatch):
    provider = Provider({
        0: {"startAt": 0, "total": 2, "comments": [{"id": "1", "body": "first complete body"}]},
        1: {"startAt": 1, "total": 2, "comments": [{"id": "2", "body": "X" * 800}]},
    })
    source, checkpoint, saved = reader(tmp_path, provider), {}, []
    monkeypatch.setattr(limits, "MAX_SOURCE_BYTES", 600)
    with pytest.raises(limits.TrackingLimitReached):
        source.comments({"key": "P-1", "fields": {"updated": "v1"}}, checkpoint,
                        lambda: saved.append(encode(checkpoint)))
    assert checkpoint["comments"] == [{"id": "1", "body": "first complete body"}]
    assert checkpoint["commentsComplete"] is False
    assert len(checkpoint["commentPages"]) == len(saved) == 1
    assert source.store.source(source.key("comments", ("P-1", "v1"))) is None


def test_rich_page_sizes_and_progress_report_accepted_work(tmp_path):
    provider = Provider({0: {"startAt": 0, "total": 1, "issues": [
        {"key": "P-1", "fields": {"updated": "v1"}}]}})
    source, progress = reader(tmp_path, provider), []
    source.progress = lambda stage, processed, total, current_issue=None: progress.append((stage, processed, total))
    source.search("project=P", "updated", {}, lambda: None, expand=False)
    assert provider.calls[0][1]["maxResults"] == 100
    assert progress == [("discovery", 1, 1)]
    progress.clear()
    source.hydrate([{"key": "P-1", "fields": {"updated": "v1"}}], "summary,comment", {}, lambda: None)
    assert provider.calls[-1][1]["maxResults"] == 25
    assert progress[-1] == ("hydration", 1, 1)
    assert all(stage != "discovery" for stage, _, _ in progress)


@pytest.mark.parametrize("budget", ["MAX_CHECKPOINT_BYTES", "MAX_SOURCE_BYTES"])
def test_oversized_cached_comments_remain_unaccepted_and_incomplete(tmp_path, monkeypatch, budget):
    source = reader(tmp_path, Provider({}))
    source.store.put_source(source.key("comments", ("P-1", "v1")), [{"id": "1", "body": "X" * 800}], 30)
    monkeypatch.setattr(limits, budget, 600)
    checkpoint = {}
    with pytest.raises(limits.TrackingLimitReached):
        source.comments({"key": "P-1", "fields": {"updated": "v1"}}, checkpoint, lambda: None)
    assert not checkpoint.get("comments") and not checkpoint.get("commentsComplete")
    assert source.client.provider.calls == []
