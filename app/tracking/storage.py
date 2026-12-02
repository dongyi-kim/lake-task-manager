"""Tracking checkpoints are durable records, separate from evictable source cache."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from app.infra.json_payload import encoded_size
from app.tracking import limits
from app.tracking.progress import collection_progress, status_snapshot


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def overlay_status(snapshot, current):
    for key in ("status", "errors", "progress", "updatedAt", "metrics", "autoContinue"):
        if key in current:
            snapshot[key] = current[key]
    snapshot.pop('retry', None)
    if current.get('retry'):
        snapshot['retry'] = current['retry']
    if current.get("status") in ("paused", "cancelled"):
        snapshot.setdefault("coverage", {})["complete"] = False
    return snapshot


class TrackingStore:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL,
                    created REAL NOT NULL, snapshot TEXT NOT NULL, checkpoint TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sources (
                    key TEXT PRIMARY KEY, fetched REAL NOT NULL, expires REAL NOT NULL, payload TEXT NOT NULL);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            if "status_snapshot" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN status_snapshot TEXT NOT NULL DEFAULT '{}'")
            # Never send an over-budget legacy report through a JSON parser,
            # including SQLite's parser. Keep its original evidence untouched.
            for row in db.execute("SELECT id,strftime('%Y-%m-%dT%H:%M:%SZ',created,'unixepoch') FROM runs "
                                  "WHERE status_snapshot='{}' AND length(CAST(snapshot AS BLOB))>?",
                                  (limits.MAX_SNAPSHOT_BYTES,)):
                compact = status_snapshot({"id": row[0], "status": "paused", "autoContinue": True, "request": {},
                    "createdAt": row[1], "updatedAt": row[1], "resultRevision": 0,
                    "coverage": {"complete": False}, "progress": collection_progress("discovery"),
                    "errors": [{"source": "capacity", "reason": "TrackingLimitReached",
                        "message": "저장된 결과가 현재의 안전 한도를 넘습니다. 원본은 보존했습니다. "
                                   "기간이나 대상을 줄여 새로 조회해 주세요."}]})
                db.execute("UPDATE runs SET status_snapshot=? WHERE id=?", (encode(compact), row[0]))
            # Project only bounded metadata from normal legacy reports. Coverage
            # detail lists and rich evidence never enter the startup Python heap.
            fields = ("id", "status", "request", "createdAt", "updatedAt", "asOf", "resultRevision", "metrics", "summary", "progress", "autoContinue")
            coverage = ("(SELECT json_group_object(key,json(CASE type WHEN 'true' THEN 'true' "
                        "WHEN 'false' THEN 'false' ELSE json_quote(value) END)) "
                        "FROM json_each(runs.snapshot,'$.coverage') "
                        "WHERE type IN ('integer','real','true','false','null'))")
            errors = ("(SELECT json_group_array(json(value)) FROM "
                      "(SELECT value FROM json_each(runs.snapshot,'$.errors') LIMIT 5))")
            projection = "json_object(%s,'coverage',json(%s),'errors',json(%s))" % (
                ",".join("'%s',json_extract(snapshot,'$.%s')" % (key, key) for key in fields), coverage, errors)
            for row in db.execute("SELECT id," + projection + " FROM runs WHERE status_snapshot='{}' "
                                  "AND length(CAST(snapshot AS BLOB))<=?", (limits.MAX_SNAPSHOT_BYTES,)):
                legacy = json.loads(row[1])
                if legacy.get('autoContinue') is None:
                    legacy['autoContinue'] = legacy.get('status') not in {'complete', 'cancelled'}
                compact = status_snapshot(legacy)
                compact["resultRevision"] = int(compact.get("resultRevision") or 0)
                if not compact["progress"].get("stage"):
                    coverage = compact["coverage"]
                    stage = "complete" if compact["status"] == "complete" else "analysis" if coverage.get("issuesTotal") is not None else "discovery"
                    compact["progress"] = collection_progress(stage, coverage.get("issuesComplete") or 0, coverage.get("issuesTotal"))
                db.execute("UPDATE runs SET status_snapshot=? WHERE id=?", (encode(compact), row[0]))
            # Legacy pauses were automatic error exits, not explicit user cancellations.
            db.execute("UPDATE runs SET status_snapshot=json_set(status_snapshot,'$.autoContinue',json('true')) "
                       "WHERE json_extract(status_snapshot,'$.autoContinue') IS NULL "
                       "AND json_extract(status_snapshot,'$.status') IN ('queued','running','paused','partial')")
            # The previous process cannot own a live worker after restart. Never pretend its
            # unfinished groups completed; retain checkpoints for the manager's recovery queue.
            for row in db.execute("SELECT id,status_snapshot FROM runs WHERE json_extract(status_snapshot,'$.status') IN ('queued','running')").fetchall():
                snapshot = json.loads(row[1])
                if snapshot.get("status") in ("queued", "running"):
                    snapshot["status"] = "paused"
                    snapshot.setdefault("coverage", {})["complete"] = False
                    snapshot["errors"] = [{"source": "runtime", "reason": "interrupted", "message": "수집이 중단되었습니다. 이어서 수집할 수 있습니다."}]
                    db.execute("UPDATE runs SET status_snapshot=? WHERE id=?", (encode(snapshot), row[0]))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def insert(self, snapshot, owner, scope):
        with self.lock, self.connect() as db:
            db.execute("INSERT INTO runs (id,owner,scope,created,snapshot,checkpoint,status_snapshot) VALUES (?,?,?,?,?,?,?)", (snapshot["id"], owner, scope,
                       time.time(), encode(snapshot), encode({"queries": {}, "issues": {}, "sources": {}}), encode(status_snapshot(snapshot))))

    def status(self, run_id):
        with self.connect() as db:
            row = db.execute("SELECT owner,scope,status_snapshot FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return row[0], row[1], status_snapshot(json.loads(row[2]))

    def pending(self, scope):
        """Recover accepted jobs without decoding reports or checkpoints."""
        with self.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT id FROM runs WHERE scope=? AND json_extract(status_snapshot,'$.autoContinue')=1 "
                "AND json_extract(status_snapshot,'$.status') NOT IN ('complete','cancelled') ORDER BY created", (scope,))]

    def save_status(self, run_id, snapshot):
        with self.lock, self.connect() as db:
            db.execute("UPDATE runs SET status_snapshot=? WHERE id=?", (encode(status_snapshot(snapshot)), run_id))

    def set_state(self, run_id, owner, scope, state, errors=None):
        """Change state without reading or rewriting the checkpoint in Python."""
        with self.lock, self.connect() as db:
            row = db.execute("SELECT owner,scope,status_snapshot FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if row[:2] != (owner, scope):
                raise PermissionError("다른 Jira 계정 또는 연결의 수집 결과입니다.")
            snapshot = json.loads(row[2])
            if snapshot.get("status") == "complete":
                return status_snapshot(snapshot)
            snapshot["status"] = state
            snapshot.setdefault("coverage", {})["complete"] = False
            if errors is not None:
                snapshot["errors"] = errors
            compact = status_snapshot(snapshot)
            db.execute("UPDATE runs SET status_snapshot=? WHERE id=?", (encode(compact), run_id))
            return compact

    def read(self, run_id, *, checkpoint_fields=None):
        # Select checkpoint sections in SQLite before constructing Python objects.
        # Readers do not need the collector's duplicate query/analysis graphs.
        checkpoint_sql, parameters = "checkpoint", []
        if checkpoint_fields is not None:
            checkpoint_fields = tuple(dict.fromkeys(checkpoint_fields))
            paths = ["$." + json.dumps(field) for field in checkpoint_fields]
            checkpoint_sql = "json_object(%s)" % ",".join(
                "?,json_extract(checkpoint,?)" for _ in checkpoint_fields)
            for field, path in zip(checkpoint_fields, paths):
                parameters.extend((field, path))
            for path in paths:
                checkpoint_sql += ",json_type(checkpoint,?)"
                parameters.append(path)
        with self.lock, self.connect() as db:
            sizes = db.execute("SELECT length(CAST(snapshot AS BLOB)),length(CAST(checkpoint AS BLOB)) FROM runs WHERE id=?", (run_id,)).fetchone()
            if sizes is not None:
                limits.require_count(sizes[0], limits.MAX_SNAPSHOT_BYTES, "snapshot")
                if checkpoint_fields is None or checkpoint_fields:
                    limits.require_count(sizes[1], limits.MAX_CHECKPOINT_BYTES, "checkpoint")
            row = db.execute("SELECT owner,scope,snapshot,%s,status_snapshot FROM runs WHERE id=?" % checkpoint_sql,
                             [*parameters, run_id]).fetchone()
        if row is None:
            raise KeyError(run_id)
        checkpoint = json.loads(row[3])
        if checkpoint_fields is not None:
            for field, kind in zip(checkpoint_fields, row[4:-1]):
                if kind is None:
                    checkpoint.pop(field)
                elif kind in ("true", "false"):
                    checkpoint[field] = kind == "true"
        snapshot = overlay_status(json.loads(row[2]), json.loads(row[-1]))
        return row[0], row[1], snapshot, checkpoint

    def save(self, run_id, snapshot, checkpoint):
        limits.require_size(snapshot, limits.MAX_SNAPSHOT_BYTES, "snapshot")
        limits.require_size(checkpoint, limits.MAX_CHECKPOINT_BYTES, "checkpoint")
        with self.lock, self.connect() as db:
            db.execute("UPDATE runs SET snapshot=?,checkpoint=?,status_snapshot=? WHERE id=?", (encode(snapshot), encode(checkpoint), encode(status_snapshot(snapshot)), run_id))

    def update_snapshot(self, run_id, owner, scope, updater):
        """Atomically update presentation state without loading or replacing checkpoints."""
        with self.lock, self.connect() as db:
            size = db.execute("SELECT length(CAST(snapshot AS BLOB)) FROM runs WHERE id=?", (run_id,)).fetchone()
            if size:
                limits.require_count(size[0], limits.MAX_SNAPSHOT_BYTES, "snapshot")
            row = db.execute("SELECT owner,scope,snapshot,status_snapshot FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if owner != row[0] or scope != row[1]:
                raise PermissionError("다른 Jira 계정 또는 연결의 수집 결과입니다.")
            snapshot = overlay_status(json.loads(row[2]), json.loads(row[3]))
            updater(snapshot)
            limits.require_size(snapshot, limits.MAX_SNAPSHOT_BYTES, "snapshot")
            db.execute("UPDATE runs SET snapshot=?,status_snapshot=? WHERE id=?", (encode(snapshot), encode(status_snapshot(snapshot)), run_id))

    def recent(self, owner, scope, limit=20, *, lightweight=False):
        with self.lock, self.connect() as db:
            if not lightweight:
                size = db.execute("SELECT coalesce(sum(bytes),0) FROM (SELECT length(CAST(snapshot AS BLOB)) AS bytes FROM runs WHERE owner=? AND scope=? ORDER BY created DESC LIMIT ?)", (owner, scope, limit)).fetchone()[0]
                limits.require_count(size, limits.MAX_SNAPSHOT_BYTES, "recent results")
            rows = db.execute("SELECT %s FROM runs WHERE owner=? AND scope=? ORDER BY created DESC LIMIT ?" % ("status_snapshot" if lightweight else "snapshot,status_snapshot"),
                              (owner, scope, limit)).fetchall()
        return ([status_snapshot(json.loads(row[0])) for row in rows] if lightweight else
                [overlay_status(json.loads(row[0]), json.loads(row[1])) for row in rows])

    def source(self, key):
        with self.lock, self.connect() as db:
            size = db.execute("SELECT length(CAST(payload AS BLOB)) FROM sources WHERE key=? AND expires>=?", (key, time.time())).fetchone()
            if size:
                limits.require_count(size[0], limits.MAX_CHECKPOINT_BYTES, "cached source")
            row = db.execute("SELECT fetched,expires,payload FROM sources WHERE key=? AND expires>=?", (key, time.time())).fetchone()
        if row is None or row[1] < time.time():
            return None
        return {"fetchedAt": row[0], "data": json.loads(row[2])}

    def put_source(self, key, data, ttl, fetched_at=None):
        fetched_at = time.time() if fetched_at is None else fetched_at
        limits.require_size(data, limits.MAX_CHECKPOINT_BYTES, "cached source")
        with self.lock, self.connect() as db:
            db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?)", (key, fetched_at, fetched_at + ttl, encode(data)))

    def sources(self, keys):
        result = {}
        total_bytes = 0
        with self.lock, self.connect() as db:
            for offset in range(0, len(keys), 400):
                batch = keys[offset:offset + 400]
                size = db.execute("SELECT coalesce(sum(length(CAST(payload AS BLOB))),0) FROM sources WHERE expires>=? AND key IN (%s)" % ",".join("?" for _ in batch), [time.time(), *batch]).fetchone()[0]
                total_bytes += size
                limits.require_count(total_bytes, limits.MAX_CHECKPOINT_BYTES, "cached sources")
                for key, fetched, payload in db.execute("SELECT key,fetched,payload FROM sources WHERE expires>=? AND key IN (%s)" % ",".join("?" for _ in batch), [time.time(), *batch]):
                    result[key] = {"fetchedAt": fetched, "data": json.loads(payload)}
        return result

    def put_sources(self, records, ttl):
        now = time.time()
        values = []
        total_bytes = 0
        for record in records:
            key, data = record[:2]
            total_bytes += limits.require_size(data, limits.MAX_SOURCE_BYTES, "cached source")
            limits.require_count(total_bytes, limits.MAX_CHECKPOINT_BYTES, "cached sources")
            fetched = record[2] if len(record) > 2 else now
            values.append((key, fetched, fetched + ttl, encode(data)))
        with self.lock, self.connect() as db:
            db.executemany("INSERT OR REPLACE INTO sources VALUES (?,?,?,?)", values)

    def purge_sources(self):
        with self.lock, self.connect() as db:
            db.execute("DELETE FROM sources WHERE expires < ?", (time.time(),))
