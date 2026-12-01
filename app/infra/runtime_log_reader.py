"""Read only fixed runtime files, with bounded allocation and redaction on export."""
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import stat

from app.infra.runtime_diagnostics import MAX_RECORD_BYTES, safe_filename, safe_record

MAX_READ_BYTES = 256 * 1024
MAX_SCAN_BYTES = 2 * 1024 * 1024 + MAX_RECORD_BYTES
MAX_RECORDS = 200
LOG_FILES = tuple(f"{name}.jsonl{suffix}" for name in (
    "worker", "supervisor", "browser", "failures", "launcher-failures", "tray")
    for suffix in ("", ".1", ".2")) + tuple(
        f"fatal-{role}.log{suffix}" for role in ("worker", "launcher") for suffix in ("", ".1"))
_FRAME = re.compile(r'^\s*File "(.{1,2048})", line ([0-9]{1,9}) in ([A-Za-z0-9_.<> -]{1,80})$')
_FATAL = {"Fatal Python error: Aborted", "Fatal Python error: Segmentation fault",
    "Fatal Python error: Illegal instruction", "Fatal Python error: Bus error",
    "Fatal Python error: Floating point exception", "Windows fatal exception: access violation",
    "Windows fatal exception: stack overflow"}


def read_log(directory, name, limit=MAX_READ_BYTES):
    if name not in LOG_FILES:
        raise FileNotFoundError
    path = Path(directory) / name
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or path.is_symlink():
        raise FileNotFoundError
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as source:
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise FileNotFoundError
        truncated = opened.st_size > limit
        source.seek(max(0, opened.st_size - limit))
        data = source.read(limit)
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text = text.partition("\n")[2]
    metadata = {"name": name, "bytes": opened.st_size,
                "modifiedAt": datetime.fromtimestamp(opened.st_mtime, timezone.utc).isoformat()}
    return text, metadata, truncated


def records(text, name, modified_at=None):
    if ".jsonl" in name:
        for line in io.StringIO(text):
            if len(line.encode('utf8')) > MAX_RECORD_BYTES:
                continue
            try:
                value = safe_record(json.loads(line))
            except (ValueError, TypeError, RecursionError):
                continue
            if value.get("event"):
                yield {**value, "file": name}
        return
    frames, fatal_type = [], ""
    for index, line in enumerate(io.StringIO(text)):
        if index >= 2000:
            break
        line = line.rstrip('\r\n')
        if line in _FATAL:
            fatal_type = line.split(": ", 1)[-1]
        match = _FRAME.fullmatch(line)
        if match and len(frames) < 40:
            frames.append({"file": safe_filename(match[1]), "line": int(match[2]), "function": match[3]})
    if fatal_type or frames:
        yield {"event": "fatal_error", "errorType": fatal_type or "NativeFailure", "frames": frames,
               "file": name, **({"at": modified_at} if modified_at else {})}


def read_files(directory, *, limit=MAX_READ_BYTES):
    for name in LOG_FILES:
        try:
            text, metadata, truncated = read_log(directory, name, limit)
        except (OSError, ValueError):
            continue
        yield metadata, truncated, records(text, name, metadata["modifiedAt"])
