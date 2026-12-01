"""Check upstream bytes before JSON/text expansion and always dispose the response."""
import asyncio
from types import SimpleNamespace

import pytest

from app.auth.sso_session import SsoSessionProvider
from app.auth import response_body
from app.auth.base import UpstreamResponseTooLarge


class Response:
    status = 200

    def __init__(self, declared, raw=b'{}'):
        self.headers = {"content-length": str(declared)} if declared is not None else {}
        self.raw, self.reads, self.disposals = raw, 0, 0

    def body(self):
        self.reads += 1
        return self.raw

    def json(self):
        return {}

    def text(self):
        return "safe"

    def dispose(self):
        self.disposals += 1


def read(response, kind):
    provider = object.__new__(SsoSessionProvider)
    provider.base = "https://jira.example"
    calls = []
    def get(*args, **kwargs):
        calls.append(args)
        return response
    provider._context = SimpleNamespace(request=SimpleNamespace(get=get))
    operation = provider._fetch_bytes("/rest/api/2/issue/DL-1", {}) if kind == "bytes" else \
        provider._fetch("/rest/api/2/issue/DL-1", {}, kind == "text")
    try:
        return asyncio.run(operation)
    finally:
        assert response.disposals == 1
        assert len(calls) == 1, "a large payload is neither an outage nor an authentication failure"


@pytest.mark.parametrize("kind,mib", [("json", 32), ("text", 16), ("bytes", 64)])
def test_declared_oversize_is_stopped_before_python_body_copy(kind, mib):
    response = Response(mib * 1024 * 1024 + 1)
    with pytest.raises(UpstreamResponseTooLarge):
        read(response, kind)
    assert response.reads == 0


@pytest.mark.parametrize("kind,constant", [("json", "JSON_BYTES"), ("text", "TEXT_BYTES"), ("bytes", "BINARY_BYTES")])
def test_actual_decoded_bytes_are_checked_when_length_is_missing_or_wrong(monkeypatch, kind, constant):
    monkeypatch.setattr(response_body, constant, 16)
    for declared in (None, 1):
        response = Response(declared, b'x' * 17)
        with pytest.raises(UpstreamResponseTooLarge) as caught:
            read(response, kind)
        assert caught.value.limit == 16 and response.reads == 1


def test_source_size_error_has_no_global_auth_or_outage_side_effect(monkeypatch):
    from app import main
    from app.local_mcp.runtime import LocalMcpRuntime
    monkeypatch.setattr(main._client, "mark_upstream_down", lambda *_: pytest.fail("not an outage"))
    monkeypatch.setattr(main._client, "direct_session_state", lambda *_: pytest.fail("not an auth error"))
    exc = UpstreamResponseTooLarge(32)
    assert main._on_source_response_too_large(None, exc).status_code == 413
    runtime = object.__new__(LocalMcpRuntime)
    runtime.classify_error = lambda *_: pytest.fail("not an outage")
    error = runtime._error(exc)
    assert error["code"] == "source_response_too_large"
    assert not error["retryable"] and not error["needLogin"]
