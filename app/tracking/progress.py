"""Small persisted collection state; polling never needs report or raw evidence."""
from datetime import datetime

from app.tracking.analysis import KST


def status_snapshot(snapshot):
    result = {key: snapshot.get(key) for key in (
        "id", "status", "request", "createdAt", "updatedAt", "asOf", "resultRevision")}
    result['autoContinue'] = snapshot.get('autoContinue') is True
    if snapshot.get('retry'):
        result['retry'] = {key: snapshot['retry'][key] for key in
                           ('attempt', 'reason', 'nextAttemptAt', 'needLogin') if key in snapshot['retry']}
    result["metrics"] = {key: value for key, value in (snapshot.get("metrics") or {}).items()
                         if isinstance(value, (int, float, bool, str)) or value is None}
    result["summary"] = {key: value for key, value in (snapshot.get("summary") or {}).items()
                         if isinstance(value, (int, float, bool)) or value is None}
    result["coverage"] = {key: value for key, value in (snapshot.get("coverage") or {}).items()
                          if isinstance(value, (int, float, bool)) or value is None}
    progress = snapshot.get("progress") or {}
    result["progress"] = {key: progress[key] for key in
        ("stage", "processed", "total", "currentIssue", "updatedAt") if key in progress}
    result["errors"] = [{key: (str(value)[:300] if not isinstance(value, (bool, int)) else value)
                         for key, value in error.items() if key in ("source", "reason", "message", "needLogin")}
                        for error in (snapshot.get("errors") or [])[:5]]
    return result


def collection_progress(stage, processed=0, total=None, current_issue=None):
    return {"stage": stage, "processed": max(0, int(processed)),
            "total": max(0, int(total)) if total is not None else None,
            "currentIssue": current_issue, "updatedAt": datetime.now(KST).isoformat()}
