"""Exercise the real SSO response-status contract before detail-read fallback."""
import json
from types import SimpleNamespace

import pytest

from runtime.test_sso_parallel import provider  # noqa: F401


@pytest.mark.parametrize('status', [404, 405, 501])
def test_native_sso_unsupported_comment_detail_uses_paged_fallback(provider, jira_client_factory, status):
    calls, disposed = [], []
    class Response:
        def __init__(self, status, value):
            self.status = status
            self.data = json.dumps(value).encode()
            self.headers = {'content-type': 'application/json', 'content-length': str(len(self.data))}
        async def body(self):
            return self.data
        async def dispose(self):
            disposed.append(self.status)
    async def get(url, **kwargs):
        calls.append((url, kwargs.get('params')))
        if url.endswith('/77'):
            return Response(status, {'errorMessages': ['unsupported'], 'errors': {}})
        return Response(200, {'startAt': 0, 'total': 1, 'comments': [{'id': '77', 'body': '<p>完整正文</p>'}]})
    provider._context.request = SimpleNamespace(get=get)
    client = jira_client_factory(lambda *_a, **_kw: {})
    client._provider = provider
    assert '完整正文' in client.issue_comment('DL-1', '77')['html']
    assert len(calls) == 2 and calls[1][1]['maxResults'] == 20
    assert disposed == [status, 200]


def test_basic_single_comment_capability_status_is_preserved(monkeypatch):
    from app.auth.base import UpstreamError
    from app.auth.basic import BasicAuthProvider
    provider = BasicAuthProvider('https://jira.invalid/context', 'fixture', 'fixture')
    monkeypatch.setattr(provider.session, 'get', lambda *_a, **_kw: SimpleNamespace(status_code=501, text='unsupported'))
    with pytest.raises(UpstreamError) as error:
        provider.get_json('/rest/api/2/issue/DL-1/comment/77')
    assert error.value.status == 501
