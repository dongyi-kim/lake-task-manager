"""Durable asynchronous runs. Every unfinished group remains resumable."""
from __future__ import annotations

from concurrent.futures import CancelledError
from contextvars import copy_context
from datetime import datetime, timedelta
import hashlib
from collections import deque
from pathlib import Path
import threading
import time
from uuid import uuid4

from app.auth.base import PermissionDenied, SessionExpired, UpstreamBusy, UpstreamError, UpstreamUnavailable, background_upstream
from app.infra.settings import is_manager, load_people, load_plan
from app.infra.resource_pressure import resource_pressure
from app.infra.work_queue import request_cancelled
from app.domain.progress import VOC_COMPONENT
from app.tracking.analysis import KST, analyze_issue, build_result, identity_aliases, instant, period_bounds, person
from app.tracking.source import IncompleteSource, TrackingSource
from app.tracking.presentation import present_comments
from app.tracking.names import remember_tracking_names, tracking_name_observations
from app.tracking.activity import project_activity
from app.tracking.scope import module_candidates
from app.tracking.diagnostics import collection_funnel, issue_counts
from app.tracking.storage import TrackingStore, encode
from app.tracking import limits
from app.tracking.progress import collection_progress


class CollectionPressure(UpstreamBusy):
    """Local memory pressure requires a metadata-only pause, unlike Jira busy."""


def check_collection_pressure():
    try:
        resource_pressure.check()
    except UpstreamBusy as exc:
        raise CollectionPressure(str(exc)) from exc


class TrackingManager:
    def __init__(self, client, db_path=None, *, plan_loader=load_plan, people_loader=load_people):
        self.client = client
        self.store = TrackingStore(db_path or Path(client.s.cache_db_path).with_name("tracking.sqlite3"))
        self.plan_loader, self.people_loader = plan_loader, people_loader
        self.lock = threading.RLock()
        self.page_slots = threading.BoundedSemaphore(2)
        self.result_slots = threading.BoundedSemaphore(1)
        self.workers, self.controls, self.summary_locks = {}, {}, {}
        self._active_run = None
        self._collector_lock = threading.Lock()
        self._pending_runs = deque()
        self._runner = None
        self._automatic = set()
        self._queue_wakeup = threading.Event()
        self._next_dispatch_attempt = 0.0
        for run_id in self.store.pending(self.scope()):
            self._reserve(run_id)
            self._start(run_id, background=True)

    def authorize(self):
        me = self.client.current_user_for_authorization()
        if not me or not me.get("id"):
            raise SessionExpired("Jira 사용자를 확인해 주세요.")
        if not is_manager(self.client.s, me):
            raise PermissionError("Tracking 조회 권한이 없습니다.")
        return str(me["id"]).casefold(), self.scope()

    def scope(self):
        return encode({"env": self.client.env, "base": getattr(self.client.s, "jira_base", ""),
                       "projects": getattr(self.client.s, "search_jira_projects", [self.client.s.project_key])})

    def options(self):
        owner, scope = self.authorize()
        people = self.people_loader()
        today = datetime.now(KST).date()
        names = {}
        for uid in sorted({str(uid) for ids in people.values() for uid in ids}):
            # Display-only cache lookup: option rendering never performs N people REST calls.
            name = (self.client.display_name_cached(uid) if hasattr(self.client, "display_name_cached") else None) or uid
            names[uid] = name
        attempted = getattr(self, "_name_bootstrap_attempted", {})
        missing = {uid for uid, name in names.items() if name == uid}
        pending = missing - attempted.get((owner, scope), set())
        if pending and callable(getattr(self.client, "remember_display_name", None)):
            observations = {}
            try:
                name_snapshots = self.store.recent(owner, scope, limit=1)
            except limits.TrackingLimitReached:
                name_snapshots = []  # Oversized old reports must not disable query options.
            for snapshot in name_snapshots:
                for uid, observation in tracking_name_observations(snapshot, people=pending).items():
                    if uid not in observations or observations[uid][1] < observation[1]:
                        observations[uid] = observation
            remember_tracking_names(self.client, observations)
            for uid in pending:
                names[uid] = self.client.display_name_cached(uid) or uid
            attempted[(owner, scope)] = attempted.get((owner, scope), set()) | pending
            self._name_bootstrap_attempted = attempted
        try:
            from app.agent.config import llm_ready
            ai_enabled, ai_reason = llm_ready()
        except (ImportError, TypeError, ValueError):
            ai_enabled, ai_reason = False, "AI 설정을 확인해 주세요."
        return {"people": [{"id": uid, "name": name, "modules": [m for m, ids in people.items() if uid in ids]} for uid, name in names.items()],
                "modules": [{"id": m, "name": m, "people": list(ids)} for m, ids in people.items()],
                "defaults": {"startDate": (today - timedelta(days=6)).isoformat(), "endDate": today.isoformat(), "people": [], "modules": []},
                "timezone": "Asia/Seoul", "aiEnabled": bool(ai_enabled), "aiReason": ai_reason,
                "vocComponent": getattr(self.client.s, "voc_component", None) or VOC_COMPONENT}

    def validate(self, body):
        today = datetime.now(KST).date()
        request = {"startDate": body.get("startDate") or (today - timedelta(days=6)).isoformat(),
                   "endDate": body.get("endDate") or today.isoformat()}
        period_bounds(request["startDate"], request["endDate"])
        people = self.people_loader()
        available = {str(uid).casefold() for ids in people.values() for uid in ids}
        for field in ("people", "modules"):
            values = body.get(field) or []
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise ValueError("사람과 모듈은 ID 목록으로 지정해 주세요.")
            request[field] = list(dict.fromkeys(values))
        if any(p.casefold() not in available for p in request["people"]):
            raise ValueError("설정에 없는 사람이 포함되어 있습니다.")
        if any(m not in people for m in request["modules"]):
            raise ValueError("설정에 없는 모듈이 포함되어 있습니다.")
        return request

    def create(self, body, *, background=True, lightweight=False):
        owner, scope = self.authorize()
        request = self.validate(body)
        _, upper = period_bounds(request["startDate"], request["endDate"])
        now = datetime.now(KST).isoformat()
        snapshot = {"id": uuid4().hex, "status": "queued", "autoContinue": bool(background), "request": request, "asOf": upper.isoformat(),
                    "createdAt": now, "updatedAt": now, "summary": {}, "coverage": {"complete": False, "queriesComplete": False,
                        "issuesTotal": 0, "issuesComplete": 0, "historyComplete": False, "commentsComplete": False, "missing": []},
                    "metrics": {"restRequests": 0, "requestBytes": 0, "responseBytes": 0, "retries": 0,
                        "cacheHits": 0, "elapsedMs": 0, "firstResultMs": None, "mcpCalls": 0, "llmTokens": 0,
                        "scope": "collection", "byteMeasurement": "utf8-json-payload", "authorizationRequestsIncluded": False},
                    "issues": [], "events": [], "tree": [], "errors": [],
                    "resultRevision": 0, "progress": collection_progress("discovery")}
        # Reserve before persistence: overload must not accumulate queued runs or
        # threads retaining another collector's full checkpoint graph.
        reservation = self._reserve(snapshot["id"])
        try:
            self.store.insert(snapshot, owner, scope)
            self._start(snapshot["id"], background=background)
        except BaseException:
            self._release(snapshot["id"], reservation)
            raise
        return self._reply(snapshot["id"], lightweight)

    def _owned_status(self, run_id):
        owner, scope = self.authorize()
        stored_owner, stored_scope, snapshot = self.store.status(run_id)
        if (owner, scope) != (stored_owner, stored_scope):
            raise PermissionError("다른 Jira 계정 또는 연결의 수집 결과입니다.")
        self._ensure_runner()
        return snapshot

    def status(self, run_id):
        return self._owned_status(run_id)

    def _reply(self, run_id, lightweight):
        return self.status(run_id) if lightweight else self.get(run_id)

    def _owned(self, run_id, *, checkpoint_fields=None):
        owner, scope = self.authorize()
        stored_owner, stored_scope, _ = self.store.status(run_id)
        if (owner, scope) != (stored_owner, stored_scope):
            raise PermissionError("다른 Jira 계정 또는 연결의 수집 결과입니다.")
        stored_owner, stored_scope, snapshot, checkpoint = self.store.read(run_id, checkpoint_fields=checkpoint_fields)
        if owner != stored_owner or scope != stored_scope:
            raise PermissionError("다른 Jira 계정 또는 연결의 수집 결과입니다.")
        return snapshot, checkpoint

    def get(self, run_id):
        self.result_slots.acquire()
        try:
            resource_pressure.wait_sync()
            snapshot, checkpoint = self._owned(run_id, checkpoint_fields=("issues", "sources"))
            result = present_comments(snapshot, self.client, checkpoint)
            limits.require_size(result, limits.MAX_SNAPSHOT_BYTES, "result")
            return result
        finally:
            self.result_slots.release()

    def list(self, *, lightweight=False):
        owner, scope = self.authorize()
        self._ensure_runner()
        if lightweight:
            return self.store.recent(owner, scope, lightweight=True)
        self.result_slots.acquire()
        try:
            resource_pressure.wait_sync()
            result = [project_activity(snapshot) for snapshot in self.store.recent(owner, scope)]
            limits.require_size(result, limits.MAX_SNAPSHOT_BYTES, "recent results")
            return result
        finally:
            self.result_slots.release()

    def _reserve(self, run_id):
        with self.lock:
            signal = self.controls[run_id] = threading.Event()
            return signal

    def _release(self, run_id, reservation):
        with self.lock:
            if self.controls.get(run_id) is reservation:
                self.controls.pop(run_id, None)
                self.workers.pop(run_id, None)
                self._automatic.discard(run_id)
                self._pending_runs = deque(item for item in self._pending_runs if item[0] != run_id)
                if self._active_run == run_id:
                    self._active_run = None
                self._queue_wakeup.set()

    def _execute(self, run_id):
        signal = self.controls[run_id]
        automatic = run_id in self._automatic
        try:
            with self._collector_lock:
                if automatic:
                    check_collection_pressure()
                    owner, scope, _ = self.store.status(run_id)
                    if self.authorize() != (owner, scope):
                        raise PermissionError("수집 중 Jira 계정 또는 연결이 변경되었습니다.")
                while not signal.is_set():
                    try:
                        resource_pressure.check()
                        break
                    except UpstreamBusy:
                        signal.wait(.2)
                if not signal.is_set():
                    with self.lock:
                        self._active_run = run_id
                    self._work(run_id)
        except Exception as exc:
            # Setup (plan/checkpoint loading) precedes _work's collection try.
            # No raw graph is needed to keep an accepted job alive after setup failure.
            owner, scope, _ = self.store.status(run_id)
            auth = isinstance(exc, SessionExpired) and (not isinstance(exc, UpstreamError) or exc.status == 401)
            self.store.set_state(run_id, owner, scope, "cancelled" if signal.is_set() else "running" if automatic else "paused",
                [{"source": "runtime", "reason": type(exc).__name__,
                  "needLogin": auth, "message": "저장된 수집 지점에서 자동으로 다시 시도합니다." if automatic
                  else str(exc) if isinstance(exc, limits.TrackingLimitReached) else "수집이 중단되었습니다. 이어서 수집할 수 있습니다."}])
        finally:
            if not automatic:
                self._release(run_id, signal)

    def retry_delay(self, attempt):
        return min(30, 2 ** min(max(0, attempt - 1), 5))

    def _retry(self, run_id, signal):
        """Yield the collector while retaining only compact accepted-job metadata."""
        owner, scope, state = self.store.status(run_id)
        if signal.is_set() or state['status'] == 'cancelled':
            self.store.set_state(run_id, owner, scope, 'cancelled')
            return None
        if state['status'] == 'complete':
            return None
        attempt = (state.get('metrics') or {}).get('automaticRetries', 0) + 1
        delay = self.retry_delay(attempt)
        error = next(iter(state.get('errors') or []), {})
        auth = error.get('needLogin') is True
        state['status'] = 'running'
        state['metrics']['retries'] = state['metrics'].get('retries', 0) + 1
        state['metrics']['automaticRetries'] = attempt
        state['updatedAt'] = datetime.now(KST).isoformat()
        state['retry'] = {'attempt': attempt, 'reason': error.get('reason', 'IncompleteSource'),
                          'nextAttemptAt': (datetime.now(KST) + timedelta(seconds=delay)).isoformat(), 'needLogin': auth}
        with self.store.lock:
            if signal.is_set():
                self.store.set_state(run_id, owner, scope, 'cancelled')
                return None
            self.store.save_status(run_id, state)
        return time.monotonic() + delay

    def _start(self, run_id, *, background):
        if background:
            # Checkpoint persistence may hold the store lock; never hold the
            # control lock while waiting for that write (cancel must signal now).
            with self.store.lock:
                _, _, state = self.store.status(run_id)
                if state['status'] not in {'complete', 'cancelled'} and (
                        not state.get('autoContinue') or state['status'] in {'paused', 'partial'}):
                    state['autoContinue'] = True
                    state['status'] = 'queued'
                    state['errors'] = []
                    self.store.save_status(run_id, state)
            if state['status'] in {'complete', 'cancelled'}:
                self._release(run_id, self.controls[run_id])
                return
        with self.lock:
            if background:
                self._automatic.add(run_id)
                context = copy_context()
                # Accepted durable jobs outlive the HTTP connection that created
                # them. Their explicit Tracking cancel signal owns cancellation.
                context.run(request_cancelled.set, None)
                self._pending_runs.append((run_id, context, 0))
                self._queue_wakeup.set()
                self._ensure_runner()
                if self._runner is not None:
                    self.workers[run_id] = self._runner
                return
        self._execute(run_id)

    def _ensure_runner(self):
        with self.lock:
            if not self._pending_runs or self._runner is not None and self._runner.is_alive():
                return
            now = time.monotonic()
            if now < self._next_dispatch_attempt:
                return
            try:
                runner = threading.Thread(target=self._drain, daemon=True, name='tracking-collector')
                runner.start()
            except (RuntimeError, OSError, MemoryError):
                # The request is already durable. A later control read/new request
                # retries dispatch without asking the user to recreate the job.
                self._runner = None
                self._next_dispatch_attempt = now + 1
                return
            self._next_dispatch_attempt = 0.0
            self._runner = runner
            for run_id, _, _ in self._pending_runs:
                if run_id in self.controls:
                    self.workers[run_id] = runner

    def _drain(self):
        while True:
            item = None
            with self.lock:
                if not self._pending_runs:
                    self._runner = None
                    return
                now = time.monotonic()
                for index, candidate in enumerate(self._pending_runs):
                    signal = self.controls.get(candidate[0])
                    if signal is None or signal.is_set() or candidate[2] <= now:
                        item = candidate
                        del self._pending_runs[index]
                        break
                if item is None:
                    delay = max(0, min(candidate[2] for candidate in self._pending_runs) - now)
                    self._queue_wakeup.clear()
            if item is None:
                self._queue_wakeup.wait(delay)
                continue
            run_id, context, _ = item
            signal = self.controls.get(run_id)
            if signal is None:
                continue
            try:
                if not signal.is_set():
                    _, _, state = self.store.status(run_id)
                    if state.get('retry', {}).get('needLogin'):
                        probe = getattr(self.client, 'proactive_auth_probe', None)
                        if callable(probe):
                            context.run(probe, force=True, wait=False)
                    context.run(self._execute, run_id)
                due = self._retry(run_id, signal)
            except Exception as exc:
                from app.infra.runtime_diagnostics import record_failure
                record_failure('tracking', exc)
                due = None if signal.is_set() else time.monotonic() + 30
            with self.lock:
                if self._active_run == run_id:
                    self._active_run = None
                if due is not None and not signal.is_set():
                    self._pending_runs.append((run_id, context, due))
                else:
                    self._release(run_id, signal)

    def resume(self, run_id, *, background=True, lightweight=False):
        # Inspect status without decoding any raw/source/analysis checkpoint.
        # Only the admitted collector may load the full resume graph.
        snapshot = self._owned_status(run_id)
        if snapshot["status"] == "complete":
            return self._reply(run_id, lightweight)
        if snapshot["status"] == "cancelled":
            raise ValueError("취소된 수집은 새 조회로 시작해 주세요.")
        with self.lock:
            already_active = run_id in self.controls
            if not already_active:
                reservation = self._reserve(run_id)
        if already_active:
            return self._reply(run_id, lightweight)
        try:
            snapshot = self._owned_status(run_id)
            if snapshot["status"] == "complete":
                self._release(run_id, reservation)
                return self._reply(run_id, lightweight)
            if snapshot["status"] == "cancelled" or reservation.is_set():
                raise ValueError("취소된 수집은 새 조회로 시작해 주세요.")
            if snapshot["status"] not in ("queued", "running"):
                snapshot["metrics"]["retries"] += 1
                snapshot["status"] = "queued"
                snapshot["errors"] = []
                with self.store.lock:
                    if reservation.is_set():
                        raise ValueError("취소된 수집은 새 조회로 시작해 주세요.")
                    self.store.save_status(run_id, snapshot)
            # Do not retain a second full graph in this caller while _work loads
            # the checkpoint on its collector thread.
            del snapshot
            self._start(run_id, background=background)
        except BaseException:
            self._release(run_id, reservation)
            raise
        return self._reply(run_id, lightweight)

    def cancel(self, run_id, *, lightweight=False):
        # Authenticate before taking the storage lock: authorization may do I/O.
        # Serialize the checkpoint read/write with collector persistence so a
        # cancellation cannot replace newer completed groups with an older copy.
        owner, scope = self.authorize()
        stored_owner, stored_scope, snapshot = self.store.status(run_id)
        if owner != stored_owner or scope != stored_scope:
            raise PermissionError("다른 Jira 계정 또는 연결의 수집 결과입니다.")
        if snapshot["status"] != "complete":
            with self.lock:
                signal = self.controls.get(run_id)
                if signal is not None:
                    signal.set()
                    self._queue_wakeup.set()
            self.store.set_state(run_id, owner, scope, "cancelled")
        return self._reply(run_id, lightweight)

    def wait(self, run_id, timeout=60):
        with self.lock:
            worker = self.workers.get(run_id)
        if worker:
            worker.join(timeout)
        return self.get(run_id)

    def record_summary(self, run_id, result):
        # Authentication may perform I/O; never hold a storage lock while waiting
        # for it. The owned snapshot update itself never reads the resume graph.
        owner, scope = self.authorize()

        def publish(snapshot):
            snapshot["_activitySummaryEventIds"] = sorted(event["id"] for event in project_activity(snapshot).get("events") or [])
            snapshot["aiSummary"] = result
            usage = result.get("usage") or {}
            snapshot["metrics"]["llmTokens"] += int(usage.get("totalTokens") or 0)

        self.store.update_snapshot(run_id, owner, scope, publish)
        return result

    def _work(self, run_id):
        owner, scope, snapshot, cp = self.store.read(run_id)
        initial_elapsed = snapshot["metrics"]["elapsedMs"]
        started = time.monotonic()
        signal = self.controls[run_id]
        request = snapshot["request"]
        start, _ = period_bounds(request["startDate"], request["endDate"])
        upper = instant(snapshot["asOf"])
        snapshot["status"] = "running"
        snapshot.pop('retry', None)
        snapshot["errors"] = []
        analyzed = dict(cp.get("analyzed") or {})
        preserve_checkpoint = False
        progress_written = 0.0

        def progress(stage, processed=0, total=None, current_issue=None):
            nonlocal progress_written
            with self.store.lock:
                previous_stage = snapshot.get("progress", {}).get("stage")
                snapshot["progress"] = collection_progress(stage, processed, total, current_issue)
                snapshot["updatedAt"] = snapshot["progress"]["updatedAt"]
                snapshot["metrics"]["elapsedMs"] = initial_elapsed + round((time.monotonic() - started) * 1000)
                if signal.is_set():
                    snapshot["status"] = "cancelled"
                now = time.monotonic()
                if (stage != previous_stage or not progress_written or now - progress_written >= .5
                        or total is not None and processed == total or signal.is_set()):
                    self.store.save_status(run_id, snapshot)
                    progress_written = now

        def persist():
            check_collection_pressure()
            snapshot["updatedAt"] = datetime.now(KST).isoformat()
            snapshot["metrics"]["elapsedMs"] = initial_elapsed + round((time.monotonic() - started) * 1000)
            # A concurrent cancel must survive the completion of an in-flight REST request.
            with self.store.lock:
                if signal.is_set():
                    snapshot["status"] = "cancelled"
                self.store.save(run_id, snapshot, cp)

        def check():
            if signal.is_set():
                raise CancelledError()
            check_collection_pressure()
            actual_owner, actual_scope = self.authorize()
            if actual_owner != owner or actual_scope != scope:
                raise PermissionError("수집 중 Jira 계정 또는 연결이 변경되었습니다.")

        namespace = hashlib.sha256((scope + ":" + owner).encode()).hexdigest()
        source = TrackingSource(self.client, self.store, namespace, snapshot["metrics"], check, persist, self.page_slots)
        def source_progress(stage, processed=0, total=None, current_issue=None):
            # Search is also used for hydration and hierarchy; those pages must
            # not relabel a later phase as global candidate discovery.
            if stage == "discovery" and snapshot.get("progress", {}).get("stage") != "discovery":
                return
            progress(stage, processed, total, current_issue)
        source.progress = source_progress
        fields = ",".join(dict.fromkeys(["summary", "issuetype", "status", "assignee", "creator", "reporter", "created", "updated", "parent", "components", "subtasks", self.client.s.epic_link_field_id, "comment"]))
        plan = self.plan_loader()
        selected_modules = set(request["modules"])
        module_scope_options = {"module_people": self.people_loader()}
        voc_component = cp.setdefault("collectionVocComponent", getattr(self.client.s, "voc_component", None) or VOC_COMPONENT)
        collection_stages = cp.setdefault("collectionStages", {})
        if selected_modules and cp.get("moduleScopeVersion") != 2:
            # Old paused runs may have completed discovery with a narrower scope.
            # Re-discover candidates once; preserve expensive raw/history/comment work.
            for label in list(cp["queries"]):
                if label.startswith(("candidates", "peopleCandidates:", "scopeParents:")):
                    del cp["queries"][label]
            cp["scopeParents"] = {}
            collection_stages.clear()
            cp["moduleScopeVersion"] = 2
        allowed_epics = {e.get("key") or e.get("ticket") for task in plan.get("wbs", [])
                         if not selected_modules or task["module"] in selected_modules for e in task.get("epics", [])}

        def publish(queries_complete=False):
            check_collection_pressure()
            active = [record["issue"] for record in analyzed.values()
                      if record["issue"].get("inScope") or record["issue"].get("scopeUncertain")]
            all_raw = cp["issues"]
            # Resolve parent->Epic through the current source graph, including Sub-Tasks.
            def epic_of(issue):
                parent = issue.get("parentKey")
                seen = set()
                while parent and parent not in seen:
                    seen.add(parent)
                    raw_parent = all_raw.get(parent) or {}
                    pf = raw_parent.get("fields") or {}
                    if pf.get(self.client.s.epic_link_field_id):
                        return pf[self.client.s.epic_link_field_id]
                    if parent in allowed_epics:
                        return parent
                    parent = (pf.get("parent") or {}).get("key")
                return issue.get("epicKey") or ""
            for issue in active:
                if not issue.get("epicKey"):
                    issue["epicKey"] = epic_of(issue)
            if selected_modules:
                scope_rows = [all_raw[key] for key in cp.get("candidateKeys", []) if key in all_raw]
                scoped, _, uncertain = module_candidates(scope_rows, selected_modules, allowed_epics,
                                                        self.client.s.epic_link_field_id, all_raw, **module_scope_options)
                scoped_keys = {raw["key"] for raw in scoped}
                cp["moduleScopeUnknown"] = sorted(uncertain)
                active = [issue for issue in active if issue["key"] in scoped_keys]
            active_keys = {i["key"] for i in active}
            event_list = [e for i in active for e in i["events"]]
            missing = [m for key, record in analyzed.items() for m in record["missing"]
                       if key in active_keys or record["issue"].get("scopeUncertain")]
            # Candidate completeness is global: unclassified/out-of-scope rows with missing
            # history cannot be silently discarded merely because their scope is unproven.
            for key, record in analyzed.items():
                if not record["issue"]["coverage"]["complete"]:
                    for m in record["missing"]:
                        if m not in missing:
                            missing.append(m)
            candidates = cp.get("candidateKeys", [])
            pending = [key for key in candidates if key not in analyzed]
            missing += [{"issueKey": key, "source": "issue", "reason": "pending"} for key in pending]
            missing += [{"issueKey": key, "source": "moduleScope", "reason": "unresolvedCurrentHierarchy"} for key in cp.get("moduleScopeUnknown", [])]
            complete = queries_complete and not missing and len(analyzed) == len(candidates) and snapshot["status"] == "running" and not snapshot["errors"]
            ancestors = []
            needed = {i.get("parentKey") for i in active} | {i.get("epicKey") for i in active}
            while needed:
                key = needed.pop()
                if not key or key in active_keys:
                    continue
                active_keys.add(key)
                if key in all_raw:
                    raw = all_raw[key]
                    parent_issue, _, _ = analyze_issue(raw, [], start, upper, set(), {}, self.client.s.epic_link_field_id, False, False)
                    parent_issue.update(events=[], eventIds=[], contextOnly=True)
                    ancestors.append(parent_issue)
                    needed.update((parent_issue.get("parentKey"), parent_issue.get("epicKey")))
            result = build_result(active + ancestors, event_list, plan, request["modules"], complete)
            snapshot.update(result)
            snapshot["resultRevision"] = int(snapshot.get("resultRevision") or 0) + 1
            snapshot["coverage"] = {"complete": complete, "queriesComplete": queries_complete,
                "issuesTotal": len(candidates), "issuesComplete": sum(bool(r["issue"]["coverage"]["complete"]) for r in analyzed.values()),
                "candidatesDiscovered": cp.get("discoveredTotal", len(candidates)),
                "historyComplete": queries_complete and not any(m["source"] in ("history", "statusCategories", "assignmentIdentity", "issue") for m in missing),
                "scopeComplete": queries_complete and not any(m["source"] in ("assignmentIdentity", "moduleScope", "issue") for m in missing),
                "commentsComplete": queries_complete and not any(m["source"] in ("comments", "issue") for m in missing),
                "missing": missing, "fieldChanges": "opportunistic", "commentEdits": "latestObservedOnly",
                "hierarchy": "currentConfiguration", "cachePolicy": {"hotSeconds": source.HOT_TTL, "coolDays": 7},
                "sourceFetchedAt": [datetime.fromtimestamp(t, KST).isoformat() for t in sorted(set(source.source_times))]}
            snapshot["coverage"]["candidateStrategy"] = cp.get("candidateStrategy", "pending")
            snapshot["coverage"]["funnel"] = collection_funnel(cp, analyzed, active, voc_component, queries_complete)
            if snapshot["events"] and snapshot["metrics"]["firstResultMs"] is None:
                snapshot["metrics"]["firstResultMs"] = initial_elapsed + round((time.monotonic() - started) * 1000)
            cp["analyzed"] = analyzed
            persist()

        try:
            with background_upstream():
                check()
                progress("discovery")
                categories = source.statuses()
                projects = getattr(self.client.s, "search_jira_projects", [self.client.s.project_key])
                if not projects:
                    raise ValueError("Jira 검색 프로젝트 범위를 설정해 주세요.")
                def quote(value):
                    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'
                # Jira date literals use the user's server timezone. One conservative day
                # before KST midnight prevents excluding boundary activity; local comparison
                # remains exact. There is intentionally no updated upper bound.
                lower = (start - timedelta(days=1)).date().isoformat()
                candidate_scopes = ["project in (%s)" % ",".join(quote(p) for p in projects)]
                if selected_modules:
                    # Task module queries also find roster work outside search projects.
                    # Keep configured project coverage for components/hierarchy/history.
                    # Module names need not be Jira component names; adding them to
                    # global JQL could invalidate otherwise valid roster work.
                    members = sorted({str(uid).strip() for module in selected_modules
                                      for uid in module_scope_options["module_people"].get(module, []) if str(uid).strip()})
                    if members:
                        for role in ("assignee", "reporter"):
                            candidate_scopes.append("%s in (%s)" % (role, ",".join(quote(uid) for uid in members)))
                base_jql = "(" + " OR ".join(candidate_scopes) + ") AND updated >= " + quote(lower)
                query_cp = cp["queries"].setdefault("candidates", {})
                discovery_fields = ",".join(["updated", "components", "parent", "issuetype", self.client.s.epic_link_field_id] +
                                            (["assignee", "reporter"] if selected_modules else []))
                capability_key = source.key("capability", "historicalPeopleSelector")
                capability = self.store.source(capability_key)
                selected_people = request["people"]
                use_selector = bool(selected_people) and not (capability and capability["data"] is False) and not cp.get("selectorUnsupported")
                discovered = []
                if use_selector:
                    # Jira DC 8.20 updatedBy includes creation, field updates, comments,
                    # and their last edit. WAS IN separately covers period responsibility.
                    # Date-only predicates are deliberately wider than the exact KST window.
                    upper_date = (upper.astimezone(KST) + timedelta(days=1)).date().isoformat()
                    try:
                        for offset in range(0, len(selected_people), 25):
                            group = selected_people[offset:offset + 25]
                            selector = ["assignee WAS IN (%s) DURING (%s,%s)" % (",".join(quote(p) for p in group), quote(lower), quote(upper_date))]
                            selector += ["issuekey IN updatedBy(%s,%s,%s)" % (quote(p), quote(lower), quote(upper_date)) for p in group]
                            scoped_jql = base_jql + " AND (" + " OR ".join(selector) + ") ORDER BY key ASC"
                            group_cp = cp["queries"].setdefault("peopleCandidates:" + str(offset), {})
                            discovered += source.search(scoped_jql, discovery_fields, group_cp, persist, expand=False, allow_cache=False)
                        query_cp["complete"] = True
                        cp["candidateStrategy"] = "periodAssigneeAndActor"
                    except UpstreamError as exc:
                        if exc.status != 400:
                            raise
                        cp["selectorUnsupported"] = True
                        self.store.put_source(capability_key, False, source.COOL_TTL)
                        use_selector = False
                        discovered = []
                if not use_selector:
                    cp["candidateStrategy"] = "broadFallback" if selected_people else "projectActivity"
                    broad_cp = cp["queries"].setdefault("candidatesBroad", {})
                    discovered = source.search(base_jql + " ORDER BY key ASC", discovery_fields, broad_cp, persist, expand=False, allow_cache=False)
                    query_cp["complete"] = bool(broad_cp.get("complete"))
                discovered = list({raw["key"]: raw for raw in discovered}.values())
                cp["discoveredTotal"] = len(discovered)
                collection_stages["discovery"] = {**issue_counts(discovered, voc_component), "complete": True}
                progress("scope", 0, len(discovered))
                if selected_modules:
                    parents = cp.setdefault("scopeParents", {})
                    attempted = set()
                    cp["scopeParentMissing"] = []
                    while True:
                        scoped, needed, uncertain = module_candidates(discovered, selected_modules, allowed_epics,
                                                                     self.client.s.epic_link_field_id, parents, **module_scope_options)
                        needed = sorted(needed - attempted)
                        if not needed:
                            break
                        for offset in range(0, len(needed), 100):
                            keys = needed[offset:offset + 100]
                            label = "scopeParents:" + ",".join(keys)
                            parent_cp = cp["queries"].setdefault(label, {})
                            if parent_cp.get("complete") and not parent_cp.get("issues"):
                                parent_cp.clear()
                            fetched = source.search("key in (%s) ORDER BY key ASC" % ",".join(quote(k) for k in keys),
                                discovery_fields, parent_cp, persist, expand=False, allow_cache=False)
                            parents.update({row["key"]: {**row, "_trackingLightOnly": True} for row in fetched})
                            cp["scopeParentMissing"].extend(set(keys) - {row["key"] for row in fetched})
                            attempted.update(keys)
                    cp["moduleScopeUnknown"] = sorted(uncertain)
                    cp["issues"].update(parents)
                    discovered = scoped
                collection_stages["module"] = {**issue_counts(discovered, voc_component), "complete": True}
                progress("hydration", 0, len(discovered))
                rows = source.hydrate(discovered, fields, cp["queries"], persist)
                collection_stages["hydrated"] = {**issue_counts(rows, voc_component), "complete": True}
                previous_candidates = set(cp.get("candidateKeys", []))
                cp["candidateKeys"] = [raw["key"] for raw in rows]
                current_candidates = set(cp["candidateKeys"])
                analyzed = {key: record for key, record in analyzed.items() if key in current_candidates}
                for key in previous_candidates - current_candidates:
                    cp["issues"].pop(key, None)
                cp["issues"].update({raw["key"]: raw for raw in rows})
                aliases = {str(uid).casefold(): str(uid).casefold() for ids in self.people_loader().values() for uid in ids}
                for raw in rows:
                    aliases.update(identity_aliases(raw))
                persist()
                progress("analysis", len(analyzed), len(rows))
                def collect(raw):
                    check()
                    key = raw["key"]
                    old = analyzed.get(key)
                    if old and old["issue"]["coverage"]["complete"]:
                        return key, old
                    issue_cp = cp["sources"].setdefault(key, {})
                    local_raw = dict(raw)
                    errors = []
                    try:
                        history, history_complete = source.history(raw, issue_cp, persist, fields)
                    except (SessionExpired, UpstreamUnavailable, PermissionError):
                        raise
                    except Exception as exc:
                        history, history_complete = issue_cp.get("history") or {"histories": []}, False
                        errors.append({"issueKey": key, "source": "history", "reason": type(exc).__name__})
                    local_raw["changelog"] = history
                    try:
                        comments, comments_complete = source.comments(raw, issue_cp, persist)
                    except (limits.TrackingLimitReached, CollectionPressure):
                        # The last saved page is authoritative. A budget pause
                        # must not allocate a new analysis graph to report itself.
                        raise
                    except (SessionExpired, UpstreamUnavailable, PermissionError):
                        # Preserve completed history even if the comments transport disconnects.
                        issue, events, missing = analyze_issue(local_raw, issue_cp.get("comments", []), start, upper, set(request["people"]), categories, self.client.s.epic_link_field_id, history_complete, False, aliases)
                        analyzed[key] = {"issue": issue, "missing": missing}
                        cp["analyzed"] = analyzed
                        persist()
                        raise
                    except Exception as exc:
                        comments, comments_complete = issue_cp.get("comments", []), False
                        errors.append({"issueKey": key, "source": "comments", "reason": type(exc).__name__})
                    issue, events, missing = analyze_issue(local_raw, comments, start, upper, set(request["people"]), categories, self.client.s.epic_link_field_id, history_complete, comments_complete, aliases)
                    return key, {"issue": issue, "missing": missing + errors}

                published_at = time.monotonic()
                parallel = getattr(self.client.provider, "supports_parallel", False)
                results = self.client._query_scheduler.run_bounded(rows, collect, parallel_capable=parallel, cancelled=signal)
                for index, (key, record) in enumerate(results):
                    analyzed[key] = record
                    progress("analysis", len(analyzed), len(rows), key)
                    if index == 0 or (index + 1) % 100 == 0 or time.monotonic() - published_at >= 5:
                        publish(True)
                        published_at = time.monotonic()
                # A DC key/name pair may appear only in another issue's fallback history
                # or comments. Interpret unresolved ownership again after sharing every
                # already-collected immutable identity pair; this performs zero REST.
                for raw in rows:
                    issue_cp = cp["sources"].get(raw["key"], {})
                    full_raw = {**raw, "changelog": issue_cp.get("history") or raw.get("changelog") or {}}
                    aliases.update(identity_aliases(full_raw, issue_cp.get("comments", [])))
                if request["people"]:
                    for raw in rows:
                        key = raw["key"]
                        record = analyzed.get(key)
                        if not record or not any(m["source"] == "assignmentIdentity" for m in record["missing"]):
                            continue
                        issue_cp = cp["sources"].get(key, {})
                        full_raw = {**raw, "changelog": issue_cp.get("history") or raw.get("changelog") or {}}
                        issue, _, missing = analyze_issue(full_raw, issue_cp.get("comments", []), start, upper, set(request["people"]), categories,
                            self.client.s.epic_link_field_id, bool(issue_cp.get("historyComplete")), bool(issue_cp.get("commentsComplete")), aliases)
                        analyzed[key] = {"issue": issue, "missing": missing}
                # Fetch missing current ancestors in batches. This is hierarchy context,
                # never a reason to fetch extra history or comments.
                previously_missing = cp.pop("hierarchyMissing", [])
                progress("hierarchy")
                for label in list(cp["queries"]):
                    if label.startswith("ancestors:") and any(k in label.removeprefix("ancestors:").split(",") for k in previously_missing):
                        cp["queries"].pop(label)
                checked = {key for key, raw in cp["issues"].items() if not raw.get("_trackingLightOnly")}
                checked.update(cp.get("scopeParentMissing", []))
                while True:
                    needed = {(r.get("fields") or {}).get(self.client.s.epic_link_field_id) for r in cp["issues"].values()}
                    needed |= {((r.get("fields") or {}).get("parent") or {}).get("key") for r in cp["issues"].values()}
                    needed = sorted(k for k in needed if k and k not in checked)
                    if not needed:
                        break
                    for offset in range(0, len(needed), 100):
                        keys = needed[offset:offset + 100]
                        label = "ancestors:" + ",".join(keys)
                        hierarchy_cp = cp["queries"].setdefault(label, {})
                        fetched = source.search("key in (%s) ORDER BY key ASC" % ",".join(quote(k) for k in keys), fields.replace(",comment", ""), hierarchy_cp, persist, expand=False, allow_cache=False)
                        cp["issues"].update({raw["key"]: raw for raw in fetched})
                        checked.update(keys)
                        absent = set(keys) - {raw["key"] for raw in fetched}
                        if absent:
                            cp.setdefault("hierarchyMissing", []).extend(sorted(absent))
                if selected_modules:
                    _, _, uncertain = module_candidates(rows, selected_modules, allowed_epics, self.client.s.epic_link_field_id,
                                                        cp["issues"], **module_scope_options)
                    cp["moduleScopeUnknown"] = sorted(uncertain)
                progress("publishing", len(analyzed), len(rows))
                publish(True)
                if cp.get("hierarchyMissing"):
                    snapshot["coverage"]["complete"] = False
                    snapshot["coverage"]["missing"] += [{"issueKey": k, "source": "hierarchy", "reason": "unavailable"} for k in set(cp["hierarchyMissing"])]
                    snapshot["summary"]["provisional"] = True
                snapshot["status"] = "complete" if snapshot["coverage"]["complete"] else "running" if run_id in self._automatic else "partial"
                progress("complete" if snapshot["status"] == "complete" else "publishing", len(analyzed), len(rows))
        except (limits.TrackingLimitReached, CollectionPressure) as exc:
            # Saving or projecting the same oversized graph again would amplify
            # the pressure. Keep the last committed page and publish only status.
            preserve_checkpoint = True
            self.store.set_state(run_id, owner, scope, "cancelled" if signal.is_set() else "running" if run_id in self._automatic else "paused",
                [{"source": "capacity", "reason": type(exc).__name__, "message":
                  "처리 한도로 아직 완료하지 못했습니다. 요청을 유지하고 자동으로 다시 시도합니다."
                  if run_id in self._automatic else str(exc)}])
        except CancelledError:
            snapshot["status"] = "cancelled"
            preserve_checkpoint = True
            self.store.set_state(run_id, owner, scope, "cancelled")
        except (SessionExpired, UpstreamUnavailable, PermissionError) as exc:
            snapshot["status"] = "running" if run_id in self._automatic else "paused"
            snapshot["errors"] = [{"source": "jira", "reason": type(exc).__name__,
                                   "needLogin": isinstance(exc, SessionExpired) and (not isinstance(exc, UpstreamError) or exc.status == 401),
                                   "message": "연결·인증 복구를 기다리며 자동으로 다시 시도합니다." if run_id in self._automatic else
                                   "Jira 연결 또는 권한을 확인한 뒤 이어서 수집해 주세요."}]
            if run_id in self._automatic:
                preserve_checkpoint = True
                self.store.set_state(run_id, owner, scope, snapshot['status'], snapshot['errors'])
            else:
                publish(bool(cp["queries"].get("candidates", {}).get("complete")))
        except Exception as exc:
            snapshot["status"] = "running" if run_id in self._automatic else "partial"
            snapshot["errors"] = [{"source": "collection", "reason": type(exc).__name__,
                                   "message": str(exc) if isinstance(exc, (ValueError, IncompleteSource)) else
                                   "저장된 지점에서 자동으로 수집을 이어갑니다." if run_id in self._automatic else
                                   "수집을 완료하지 못했습니다. 이어서 수집할 수 있습니다."}]
            if run_id in self._automatic:
                preserve_checkpoint = True
                self.store.set_state(run_id, owner, scope, snapshot['status'], snapshot['errors'])
            else:
                publish(False)
        finally:
            if preserve_checkpoint and run_id in self._automatic:
                # Failed REST attempts still count; retain only metadata under pressure.
                with self.store.lock:
                    _, _, current = self.store.status(run_id)
                    current['metrics'] = snapshot['metrics']
                    current['metrics']['elapsedMs'] = initial_elapsed + round((time.monotonic() - started) * 1000)
                    current['updatedAt'] = datetime.now(KST).isoformat()
                    self.store.save_status(run_id, current)
            elif not preserve_checkpoint:
                persist()
