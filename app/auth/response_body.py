"""Bound Python response copies/decoding; Playwright still owns native HTTP buffering."""
import inspect
import json

from app.auth.base import UpstreamResponseTooLarge

JSON_BYTES = 32 * 1024 * 1024
TEXT_BYTES = 16 * 1024 * 1024
BINARY_BYTES = 64 * 1024 * 1024
IDENTITY_BYTES = 256 * 1024
DIAGNOSTIC_BYTES = 64 * 1024


def _check(size, limit):
    if size > limit:
        raise UpstreamResponseTooLarge(limit)


def _declared(response, limit):
    for name, value in (response.headers or {}).items():
        if name.lower() == "content-length":
            try:
                size = int(value)
            except (TypeError, ValueError):
                return
            _check(size, limit)
            return


def read_bytes_sync(response, limit):
    _declared(response, limit)
    raw = response.body()
    _check(len(raw), limit)
    return raw


async def read_bytes(response, limit=None):
    limit = BINARY_BYTES if limit is None else limit
    _declared(response, limit)
    raw = response.body()
    if inspect.isawaitable(raw):
        raw = await raw
    _check(len(raw), limit)
    return raw


async def read_json(response, limit=None):
    return json.loads(await read_bytes(response, JSON_BYTES if limit is None else limit))


async def read_text(response, limit=None):
    return (await read_bytes(response, TEXT_BYTES if limit is None else limit)).decode("utf-8")


def error_payload(exc):
    return {"code": "source_response_too_large", "status": 413, "error": str(exc),
            "message": str(exc), "limitBytes": exc.limit, "retryable": False, "needLogin": False}
