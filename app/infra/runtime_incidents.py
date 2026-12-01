"""Termination summaries distinguish observed exits from missing-stop inference."""
from datetime import datetime, timedelta, timezone
import hashlib
import heapq
import json

from app.infra.runtime_log_reader import MAX_RECORDS, MAX_SCAN_BYTES, read_files

MAX_INCIDENTS = 20
MAX_RESULT_BYTES = 1024 * 1024
BEFORE_SECONDS, AFTER_SECONDS = 300, 120


class _Rows:
    def __init__(self):
        self.heap, self.size, self.total = [], 0, 0

    def add(self, row, rank):
        cost = len(json.dumps(row, ensure_ascii=False).encode('utf8'))
        self.total += 1
        heapq.heappush(self.heap, (rank, self.total, row, cost))
        self.size += cost
        while len(self.heap) > MAX_RECORDS or self.size > MAX_RESULT_BYTES:
            self.size -= heapq.heappop(self.heap)[3]

    @property
    def rows(self):
        return [entry[2] for entry in self.heap]


def instant(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if result.tzinfo is not None and 1970 <= result.year < 9999:
            return result.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _summary(row, kind, source='recorded', **extra):
    at = instant(row.get('at')).isoformat()
    key = f"{kind}:{at}:{row.get('workerPid', row.get('pid', ''))}"
    return {"id": hashlib.sha256(key.encode()).hexdigest()[:20], "at": at, "kind": kind,
            "timeSource": source, **{key: row[key] for key in ('pid', 'workerPid', 'exitCode', 'errorType')
                                      if key in row}, **extra}


def incidents(rows):
    timed = sorted((row for row in rows if instant(row.get('at'))), key=lambda row: instant(row['at']))
    exits, fatals, stops = [], [], []
    for row in timed:
        code = row.get('exitCode')
        if row['event'] in {'worker_recovery', 'worker_exit'} and type(code) is int and code != 0:
            exits.append(_summary(row, 'abnormal_exit'))
        elif row['event'] == 'worker_exit' and code == 0:
            exits.append(_summary(row, 'normal_exit'))
        elif row['event'] == 'worker_stopped':
            stops.append(row)
        elif row['event'] == 'fatal_error':
            fatals.append(row)
    for row in fatals:
        candidates = [item for item in exits if item['kind'] == 'abnormal_exit'
                      and abs((instant(item['at']) - instant(row['at'])).total_seconds()) <= 30]
        if candidates:
            min(candidates, key=lambda item: abs((instant(item['at']) - instant(row['at'])).total_seconds()))[
                'errorType'] = row['errorType']
        else:
            # Finalizers or a clean child exit do not disprove a nearby native shutdown failure.
            exits = [item for item in exits if item['kind'] != 'normal_exit'
                     or abs((instant(item['at']) - instant(row['at'])).total_seconds()) > 10]
            exits.append(_summary(row, 'native_crash', 'file_modified'))
    for row in stops:
        if not any(abs((instant(item['at']) - instant(row['at'])).total_seconds()) <= 10
                   for item in exits):
            exits.append(_summary(row, 'normal_exit'))
    previous = None
    for row in timed:
        if not row.get('file', '').startswith('worker.jsonl'):
            continue
        if row['event'] == 'worker_started':
            if previous and instant(previous['at']) < instant(row['at']) and not any(
                    instant(previous['at']) <= instant(item['at']) <= instant(row['at']) for item in exits):
                exits.append(_summary(previous, 'unclean_exit', 'last_seen', detectedAt=row['at']))
            previous = row
        elif row['event'] == 'worker_stopped' and previous and row.get('pid') == previous.get('pid'):
            previous = None
        elif row['event'] == 'worker_checkpoint' and previous is None:
            previous = row  # The start may already have rotated away.
        elif previous and row.get('pid') == previous.get('pid'):
            previous = row
    unique = {row['id']: row for row in exits}
    return sorted(unique.values(), key=lambda row: instant(row['at']), reverse=True)[:MAX_INCIDENTS]


def overview(directory):
    files, hints, recent, limited = [], [], _Rows(), False
    for metadata, truncated, rows in read_files(directory):
        files.append(metadata)
        for row in rows:
            hints.append({key: value for key, value in row.items() if key not in {'frames', 'stacks', 'resources', 'components'}})
            when = instant(row.get('at'))
            recent.add(row, when.timestamp() if when else float('-inf'))
        limited |= truncated
    rows = sorted(recent.rows, key=lambda row: row.get('at', ''), reverse=True)
    return files, incidents(hints), rows, limited or recent.total > len(rows)


def view(directory, at=None):
    files, items, recent, index_limited = overview(directory)
    if at is not None:
        center = instant(at)
        if center is None:
            raise ValueError('시간대를 포함한 발생 시각을 선택해 주세요.')
    else:
        selected = next((row for row in items if row['kind'] != 'normal_exit'), items[0] if items else None)
        center = instant(selected['at']) if selected else None
    if center is None:
        return {"files": files, "incidents": items, "records": recent, "window": None, "truncated": index_limited}
    start, end = center - timedelta(seconds=BEFORE_SECONDS), center + timedelta(seconds=AFTER_SECONDS)
    selected, limited = _Rows(), False
    for _metadata, truncated, rows in read_files(directory, limit=MAX_SCAN_BYTES):
        limited |= truncated
        for row in rows:
            when = instant(row.get('at'))
            if when is None or not start <= when <= end:
                continue
            selected.add(row, -abs((when - center).total_seconds()))
    selected_rows = sorted(selected.rows, key=lambda row: instant(row['at']))
    return {"files": files, "incidents": items, "records": selected_rows,
            "window": {"at": center.isoformat(), "from": start.isoformat(), "to": end.isoformat(),
                       "beforeSeconds": BEFORE_SECONDS, "afterSeconds": AFTER_SECONDS},
            "truncated": limited or selected.total > len(selected_rows)}
