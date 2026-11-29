"""Tracking admission limits count JSON bytes without a full encoded scratch copy."""
from app.auth.base import UpstreamUnavailable
from app.infra.json_payload import encoded_size


MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_CHECKPOINT_BYTES = 128 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_CANDIDATES = 20_000


class TrackingLimitReached(UpstreamUnavailable):
    """Reject the next source while retaining previously accepted evidence."""

    def __init__(self, kind, limit, actual):
        self.kind, self.limit, self.actual = kind, limit, actual
        super().__init__("수집량이 안전 한도를 넘어 일시 중지했습니다. "
                         "저장된 결과는 유지됩니다. 기간이나 대상을 줄여 새로 조회해 주세요.")


def require_count(count, maximum, kind):
    if count > maximum:
        raise TrackingLimitReached(kind, maximum, count)
    return count


def require_size(value, maximum, kind):
    return require_count(encoded_size(value), maximum, kind)
