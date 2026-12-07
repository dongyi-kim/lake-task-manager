"""Deferred list bodies remain fully readable through one-comment acquisition."""
import pytest

from app.auth.base import PermissionDenied, SessionExpired, UpstreamResponseTooLarge, UpstreamUnavailable


def test_long_comment_detail_keeps_complete_sanitized_rich_body(jira_client_factory):
    calls = []
    body = '<p>' + '긴 댓글 한글 ' * 25000 + '</p><p><strong>마지막 문장</strong></p><script>alert(1)</script>'
    def get(path, params=None):
        calls.append((path, params))
        return {'id': '77', 'body': body, 'renderedBody': body}
    client = jira_client_factory(get)
    result = client.issue_comment('DL-1', '77')
    assert result['id'] == '77' and '<strong>마지막 문장</strong>' in result['html']
    assert result['html'].count('긴 댓글 한글 ') == 25000
    assert '<script' not in result['html'] and not result.get('bodyTooLarge')
    assert calls == [('/rest/api/2/issue/DL-1/comment/77', {'expand': 'renderedBody'})]


def test_unsupported_single_comment_read_falls_back_to_small_pages(jira_client_factory):
    calls = []
    unsupported = UpstreamUnavailable('unsupported')
    unsupported.status = 405
    def get(path, params=None):
        calls.append((path, params))
        if '/comment/' in path:
            raise unsupported
        start = params['startAt']
        return {'startAt': start, 'total': 41,
                'comments': [{'id': str(i), 'body': '<p>본문</p>'} for i in range(start, min(start + 20, 41))]}
    client = jira_client_factory(get)
    assert client.issue_comment('DL-1', '40')['id'] == '40'
    assert [params['startAt'] for path, params in calls if path.endswith('/comment')] == [0, 20, 40]
    assert all(params['maxResults'] == 20 for path, params in calls if path.endswith('/comment'))


@pytest.mark.parametrize('failure', [SessionExpired('expired'), PermissionDenied('denied')])
def test_auth_and_permission_failures_never_start_bulk_fallback(jira_client_factory, failure):
    calls = []
    def get(path, params=None):
        calls.append(path)
        raise failure
    client = jira_client_factory(get)
    with pytest.raises(type(failure)):
        client.issue_comment('DL-1', '77')
    assert calls == ['/rest/api/2/issue/DL-1/comment/77']


def test_fallback_shrinks_large_pages_without_truncating_the_requested_comment(jira_client_factory):
    sizes = []
    unsupported = UpstreamUnavailable('unsupported'); unsupported.status = 404
    def get(path, params=None):
        if '/comment/' in path:
            raise unsupported
        size = params['maxResults']; sizes.append(size)
        if size > 5:
            raise UpstreamResponseTooLarge('page too large')
        return {'startAt': 0, 'total': 1, 'comments': [{'id': '77', 'body': '<p>끝까지</p>'}]}
    client = jira_client_factory(get)
    assert '끝까지' in client.issue_comment('DL-1', '77')['html']
    assert sizes == [20, 10, 5]


def test_single_read_rejects_a_different_comment_instead_of_showing_wrong_content(jira_client_factory):
    client = jira_client_factory(lambda *_a, **_kw: {'id': '88', 'body': 'wrong'})
    with pytest.raises(UpstreamUnavailable):
        client.issue_comment('DL-1', '77')


def test_mock_single_comment_status_preserves_missing_and_issue_permissions(jira_client_factory):
    from app.auth.base import UpstreamError
    from app.auth.inprocess import InProcessProvider
    client = jira_client_factory(lambda *_a, **_kw: {})
    client._provider = InProcessProvider()
    with pytest.raises(UpstreamError) as missing:
        client.provider.get_json('/rest/api/2/issue/DL-9007/comment/not-a-comment')
    assert missing.value.status == 404
    client.provider._client.app.state.store.denied_issue_keys.add('DL-9007')
    assert client.provider._client.get('/rest/api/2/issue/DL-9007/comment/10000').status_code == 403


def test_comment_checkbox_reads_one_full_source_and_preserves_other_content(jira_client_factory):
    row = {'id': '77', 'body': '<p><input id="task-77" type="checkbox" />항목</p><p>본문 끝</p>'}
    reads, writes = [], []
    def get(path, params=None):
        reads.append(path)
        return row if '/comment/' in path else {'comments': [row]}
    client = jira_client_factory(get)
    client._provider.put_json = lambda path, body: writes.append((path, body)) or {}
    assert client.toggle_comment_checkbox('DL-1', '77', 0, True, cbid='task-77')['ok']
    assert reads == ['/rest/api/2/issue/DL-1/comment/77']
    assert 'checked' in writes[0][1]['body'] and '<p>본문 끝</p>' in writes[0][1]['body']
