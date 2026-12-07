"""A confirmed field change updates stale display values without resetting source age."""
from app.auth.inprocess import InProcessProvider
from app.infra.cache_policy import CachePolicy


def test_assignment_updates_cached_badge_and_parent_without_an_extra_jira_read(jira_client_factory):
    client = jira_client_factory(lambda *_args, **_kwargs: {})
    client._provider = InProcessProvider()
    client.cache.configure(CachePolicy())
    client.cache.revalidator = lambda *_args, **_kwargs: None
    client._submit_bg = lambda *_args, **_kwargs: None
    root = client.create_child(None, 'Task', 'assignee display root')['key']
    child = client.create_child(root, client.child_types(root)[0], 'assignee display child', parent_is_epic=False)['key']
    client.ticket_children(root)
    client.ticket_badge(child)
    cache_key = 'issueL:' + client.env + ':' + child
    before = client.cache.metadata(cache_key)
    reads, get = [], client.provider.get_json
    def read(*args, **kwargs):
        reads.append(args[0])
        return get(*args, **kwargs)
    client.provider.get_json = read
    client.set_assignee(child, 'test.ui02')
    assert reads == []
    assert client.ticket_badge(child)['assigneeId'] == 'test.ui02'
    assert client.ticket_children(root)[0]['assigneeId'] == 'test.ui02'
    assert reads == []
    after = client.cache.metadata(cache_key)
    assert after['fetchedAt'] == before['fetchedAt'] and after['invalidated']


def test_display_patch_never_overwrites_newer_rows_or_revives_removed_values(jira_client_factory):
    import time
    cache = jira_client_factory(lambda *_args, **_kwargs: {}).cache
    cache.set('issueL:mock:DL-1', {'name': 'newer source'}, 900)
    original = cache.get_with_metadata('issueL:mock:DL-1')[0]
    fence = cache.fence()
    cache.patch_values(['issueL:mock:DL-1'], lambda _value: {'name': 'stale patch'}, before=time.time() - 5, fence=fence)
    assert cache.get_with_metadata('issueL:mock:DL-1')[0] == original
    cache.invalidate('issueL:mock:DL-1')
    cache.patch_values(['issueL:mock:DL-1'], lambda _value: {'name': 'wrong generation'}, before=time.time() + 5, fence=fence)
    assert cache.get_with_metadata('issueL:mock:DL-1', retained=True)[0] == original
    cache.forget('issueL:mock:DL-1')
    cache.patch_values(['issueL:mock:DL-1'], lambda _value: {'name': 'revived'}, before=time.time() + 5, fence=cache.fence())
    assert cache.metadata('issueL:mock:DL-1') is None


def test_cold_assignment_patches_the_source_loaded_by_its_own_lineage_lookup(jira_client_factory):
    client = jira_client_factory(lambda *_args, **_kwargs: {})
    client._provider = InProcessProvider()
    client.cache.configure(CachePolicy())
    client.cache.revalidator = lambda *_args, **_kwargs: None
    client._submit_bg = lambda *_args, **_kwargs: None
    key = client.create_child(None, 'Task', 'cold assignee display')['key']
    client.cache.forget('issue:' + client.env + ':' + key)
    client.cache.forget('issueL:' + client.env + ':' + key)
    assert client.cache.metadata('issueL:' + client.env + ':' + key) is None
    client.set_assignee(key, 'test.ui02')
    assert client.ticket_badge(key)['assigneeId'] == 'test.ui02'


def test_same_ticket_assignments_queue_while_other_tickets_continue(jira_client_factory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    import threading
    import pytest
    import app.jira.assignee_display as display
    client = jira_client_factory(lambda *_args, **_kwargs: {})
    client._provider = InProcessProvider()
    client.cache.configure(CachePolicy())
    client.cache.revalidator = lambda *_args, **_kwargs: None
    client._submit_bg = lambda *_args, **_kwargs: None
    key = client.create_child(None, 'Task', 'ordered assignee')['key']
    other = client.create_child(None, 'Task', 'independent assignee')['key']
    client.ticket_badge(key); client.ticket_badge(other)
    paused, release = threading.Event(), threading.Event()
    patch = display.patch_assignee
    def hold(*args, **kwargs):
        if args[1] == key and args[2] == 'test.ui01':
            paused.set(); assert release.wait(5)
        return patch(*args, **kwargs)
    monkeypatch.setattr(display, 'patch_assignee', hold)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(client.set_assignee, key, 'test.ui01')
        assert paused.wait(5)
        second = pool.submit(client.set_assignee, key, 'test.ui02')
        independent = pool.submit(client.set_assignee, other, 'test.ui02')
        try:
            assert independent.result(timeout=3)['ok']
            with pytest.raises(TimeoutError):
                second.result(timeout=.2)
        finally:
            release.set()
        assert first.result(timeout=3)['ok'] and second.result(timeout=3)['ok']
    assert client.ticket_badge(key)['assigneeId'] == 'test.ui02'


def test_display_patch_does_not_take_over_an_existing_transaction(jira_client_factory):
    import time
    cache = jira_client_factory(lambda *_args, **_kwargs: {}).cache
    cache.set('issueL:mock:DL-1', {'name': 'original'}, 900)
    cache._conn.execute('BEGIN')
    cache.patch_values(['issueL:mock:DL-1'], lambda _value: {'name': 'new'}, before=time.time(), fence=cache.fence())
    assert cache._conn.in_transaction
    cache._conn.rollback()
    assert cache.get_with_metadata('issueL:mock:DL-1')[0] == {'name': 'original'}
