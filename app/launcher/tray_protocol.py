"""Bounded frames on the private stdin/stdout pipes inherited by one owned child."""
import json

MAX_FRAME_BYTES = 4 * 1024 * 1024


def write_frame(output, value):
    frame = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
    if len(frame) > MAX_FRAME_BYTES:
        raise ValueError("Tray state exceeds the native message limit")
    output.write(frame)
    output.flush()


def read_frame(source):
    frame = source.readline(MAX_FRAME_BYTES + 1)
    if not frame:
        return None
    if len(frame) > MAX_FRAME_BYTES or not frame.endswith(b"\n"):
        raise ValueError("Invalid native tray frame")
    value = json.loads(frame)
    if not isinstance(value, dict):
        raise ValueError("Invalid native tray message")
    return value
