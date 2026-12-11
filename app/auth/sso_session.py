"""
운영 인증 — Playwright storage_state(SSO 세션) 재사용. (../../jira_test.py 방식)

핵심: **Playwright 번들 Chromium** 을 쓴다(설치된 회사 Chrome 이 아니라).
      회사 관리형 Chrome 은 정책으로 자동화/인증서 흐름을 막아 SSO 가 깨진다 →
      정책과 무관한 깨끗한 Chromium 에서 사람이 직접 로그인하는 데모 방식이 안정적.
      Chromium 은 `playwright install chromium` 으로 준비된다(런처가 자동 처리).

동작:
  1) 로그인 1회: headed Chromium 으로 사람이 사내 SSO/인증서 로그인 → storage_state 파일 저장.
     python run.py login   (또는 화면의 'SSO 로그인' 버튼)
  2) 이후: 저장된 세션을 headless Chromium 으로 로드해 context.request 로 REST 호출(쿠키/헤더 상속).
  3) 세션 만료(수 시간~하루) → 1) 재실행.

playwright 는 prod 전용 의존(requirements-sso.txt). import 는 지연.
"""

import os
import asyncio
import inspect
import heapq
import itertools
import queue
import re
import sys
import time as _time
import weakref
from contextlib import AsyncExitStack, contextmanager, asynccontextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

from app.infra.work_queue import request_cancelled
from .comment_read import unsupported_comment_detail

# 같은 [auth] 메시지를 초당 여러 번 찍지 않게 — prod 는 상류가 단일 큐라 같은 401 이 연달아 온다.
_auth_seen = {}
_job_context = ContextVar("ltm_sso_job_context", default=None)


def _auth_log(msg):
    now = _time.monotonic()
    if now - _auth_seen.get(msg, 0) < 20.0:
        return
    _auth_seen[msg] = now
    print(msg, file=sys.stderr, flush=True)
import threading

_owner_guard = threading.Lock()
_active_guard = threading.Lock()
_active_executions = 0


def active_sso_executions():
    """Process-wide live executions, including timed-out callers and retired owners."""
    with _active_guard:
        return _active_executions


def _execution_started():
    global _active_executions
    with _active_guard:
        _active_executions += 1


def _execution_finished():
    global _active_executions
    with _active_guard:
        _active_executions -= 1

from .base import (AuthProvider, LoginRequired, PendingUpstreamOperation,
                   PermissionDenied, RequestCancelled, SessionExpired, UpstreamBusy, UpstreamError, UpstreamUnavailable,
                   WRITE_HEADERS, PRIO_BACKGROUND, PRIO_WRITE, upstream_priority)
from .sso_navigation import login_state, observe_login_page
from app.auth import response_body


def _launch(p, headless):
    """Playwright 번들 Chromium 으로 실행. 없으면 'playwright install chromium' 안내."""
    try:
        return p.chromium.launch(headless=headless, timeout=30_000)
    except Exception as e:
        raise RuntimeError(
            "Chromium 을 실행하지 못했습니다. 'playwright install chromium' 이 필요합니다. "
            "(런처 exe 는 이를 자동 수행합니다)\n원인: " + str(e))


@contextmanager
def _response_body(response):
    """Release Playwright's retained body on its owner thread after extraction.

    Cleanup must never hide a completed mutation or replace its original error.
    """
    try:
        yield response
    finally:
        try:
            response.dispose()
        except Exception:
            pass


async def _await(value):
    """Allow small synchronous test doubles while production uses the async API."""
    return await value if inspect.isawaitable(value) else value


@asynccontextmanager
async def _async_response_body(response):
    response = await _await(response)
    try:
        yield response
    finally:
        try:
            await _await(response.dispose())
        except Exception:
            pass


async def _async_login_state(context):
    state = await _await(context.storage_state())
    state["authOrigins"] = sorted(getattr(context, "_ltm_auth_origins", ()))
    return state


class SsoSessionProvider(AuthProvider):
    """Sync facade over one async Playwright owner and shared cookie jar.

    Three ordinary reads, one interactive read and one serialized mutation may
    overlap. Authentication maintenance is serialized with writes, independently
    of slow reads. Jobs pin a cookie-context generation through completion.
    """

    supports_parallel = True

    # Normal queue waits have no deadline; execution is bounded separately.
    REQUEST_TIMEOUT_MS = 120_000
    AUTH_PROBE_TIMEOUT_MS = 20_000
    START_TIMEOUT = 60  # Covers Chromium's native 30-second launch budget and context setup.
    QUEUE_TIMEOUT = 60
    JOB_TIMEOUT = 150
    RENEW_TIMEOUT = 30
    SETTLE_GRACE_SECONDS = 60
    MAX_PARALLEL_READS = 3
    MAX_LIVE_OWNERS = 2

    def __init__(self, base, store, user_agent=None):
        self.base = base.rstrip("/")
        # 세션 파일이 없으면 브라우저를 띄우기 전에 명확히 실패 → 라우트가 needLogin 으로 안내.
        if store is None or not store.any_exists():
            raise LoginRequired("저장된 SSO 세션이 없습니다. 최초 로그인이 필요합니다.")
        self._store = store
        self._state = store.merged()
        if not self._state:
            raise LoginRequired("저장된 SSO 세션이 비어 있습니다. 로그인이 필요합니다.")
        self._ua = user_agent
        # PriorityQueue — 사용자 요청(0)이 백그라운드 갱신(1)을 앞지른다.
        # 단일 큐라 백그라운드 작업이 앞에 쌓이면 사용자의 다음 조회가 그만큼 늦어진다.
        self._jobs = queue.PriorityQueue()
        self._seq = itertools.count()          # 같은 우선순위는 들어온 순서대로
        self._ready = threading.Event()
        self._broken = threading.Event()
        self._closed = threading.Event()
        self._suspect = threading.Event()
        self._settling_timer = None
        self._broken_reason = ""
        self._start_error = None
        self._context_users = {}
        # One store belongs to one JiraClient and already combines Jira,
        # Confluence and Bitbucket cookies in the same provider. Keep at most one
        # replacement beside a stuck old owner, without coupling independent
        # clients/stores. A constructor timeout must keep owning its slot too.
        with _owner_guard:
            owners = getattr(store, "_sso_provider_owners", None)
            if owners is None:
                owners = threading.BoundedSemaphore(self.MAX_LIVE_OWNERS)
                store._sso_provider_owners = owners
        owners.acquire()
        self._owner_permits = owners
        self._thread = threading.Thread(target=self._owner, name="playwright-sso", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            owners.release()
            raise
        if not self._ready.wait(self.START_TIMEOUT):
            self._mark_broken("SSO 브라우저 기동 시간 초과")
            raise UpstreamUnavailable(
                f"SSO 브라우저가 {self.START_TIMEOUT}초 안에 시작되지 않았습니다.")
        if self._start_error is not None:
            raise self._start_error

    @property
    def _context(self):
        captured = _job_context.get()
        return captured[1] if captured is not None and captured[0] is self else self._active_context

    @_context.setter
    def _context(self, value):
        self._active_context = value

    async def _close_retired_context(self, context):
        try:
            await asyncio.wait_for(_await(context.close()), timeout=5)
        except Exception:
            # A failed native cleanup retains this owner's browser permit. Retire
            # the owner rather than leaking a new context at every renewal.
            self._mark_broken("SSO 이전 인증 컨텍스트를 정리하지 못했습니다.")

    def _owner(self):
        async def run():
            try:
                await self._loop()
            except BaseException as exc:
                if not self._ready.is_set():
                    self._start_error = exc
                    self._ready.set()
                self._mark_broken("SSO owner stopped unexpectedly")
            finally:
                try:
                    await self._dispose()
                finally:
                    self._owner_permits.release()
        asyncio.run(run())

    async def _loop(self):
        """One asyncio owner, one shared cookie jar and bounded execution lanes.

        Never cancel native requests when callers leave: a dispatched mutation
        keeps ownership until its real response and cleanup have completed.
        """
        try:
            from playwright.async_api import async_playwright
            self._p = await _await(async_playwright().start())
            self._browser = await _await(_launch(self._p, headless=True))
            ctx_kw = {"storage_state": self._state}
            if self._ua:
                ctx_kw["user_agent"] = self._ua
            self._context = await _await(self._browser.new_context(**ctx_kw))
        except BaseException as exc:
            self._start_error = exc
            self._ready.set()
            return
        self._ready.set()
        running = {}
        priority_burst = 0

        async def run_job(job):
            fn, done, box = job
            try:
                box[0] = await _await(fn())
            except BaseException as exc:
                box[1] = exc
            finally:
                done.set()

        try:
            while True:
                running = {task: lane for task, lane in running.items() if not task.done()}
                if self.broken:
                    if running:
                        await asyncio.wait(running)
                    return
                selected = None
                with self._jobs.mutex:
                    candidates = sorted(self._jobs.queue)
                    maintenance_waiting = any(item[2] is not None and
                        getattr(item[2][0], "_sso_lane", "exclusive") == "maintenance"
                        for item in candidates)
                    if priority_burst >= 8 and candidates:
                        oldest = min(candidates, key=lambda item: item[1])
                        candidates.remove(oldest)
                        candidates.insert(0, oldest)
                    for item in candidates:
                        job = item[2]
                        if job is None:
                            selected = item
                            break
                        lane = getattr(job[0], "_sso_lane", "exclusive")
                        if lane == "exclusive":
                            if not running:
                                selected = item
                            break  # Drain running work before renewal/snapshot/relaunch.
                        if "exclusive" in running.values():
                            break
                        if lane == "maintenance" and any(
                                value in ("write", "maintenance") for value in running.values()):
                            continue
                        if lane == "read" and list(running.values()).count("read") >= self.MAX_PARALLEL_READS:
                            continue
                        if lane == "write" and (maintenance_waiting or any(
                                value in ("write", "maintenance") for value in running.values())):
                            continue
                        if lane == "interactive" and "interactive" in running.values():
                            continue
                        if lane == "probe" and "probe" in running.values():
                            continue
                        selected = item
                        break
                    if selected is not None:
                        self._jobs.queue.remove(selected)
                        heapq.heapify(self._jobs.queue)
                        self._jobs.not_full.notify()
                if selected is None:
                    await asyncio.sleep(.005)
                    continue
                if selected[2] is None:
                    if running:
                        await asyncio.wait(running)
                    return
                priority_burst = (priority_burst + 1) % 9
                job = selected[2]
                running[asyncio.create_task(run_job(job))] = getattr(job[0], "_sso_lane", "exclusive")
                selected = None

        except BaseException:
            # Wake queued callers immediately, then keep ownership of every
            # dispatched task until its actual outcome and cleanup complete.
            self._mark_broken("SSO dispatcher stopped unexpectedly")
            if selected is not None and selected[2] is not None:
                _fn, done, box = selected[2]
                box[1] = UpstreamUnavailable(self._broken_reason)
                done.set()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
            raise

    async def _dispose(self):
        for obj, method in ((getattr(self, "_browser", None), "close"),
                            (getattr(self, "_p", None), "stop")):
            if obj is not None:
                try:
                    await _await(getattr(obj, method)())
                except Exception:
                    pass

    @property
    def broken(self):
        return self._broken.is_set() or self._closed.is_set()

    @property
    def settling(self):
        return self._suspect.is_set()

    def _settling_changed(self, token, active):
        # One completed read must not hide another still-running mutation.
        with _owner_guard:
            pending = getattr(self, "_settling_jobs", None)
            if pending is None:
                pending = self._settling_jobs = set()
            if active:
                pending.add(token)
            else:
                pending.discard(token)
            if pending:
                self._suspect.set()
            else:
                self._suspect.clear()

    def _mark_broken(self, reason):
        """이 provider 를 격리하고 아직 실행 전인 대기 작업을 즉시 깨운다.

        Python 에서 다른 스레드의 Playwright 호출을 강제로 중단할 수는 없다. 대신 그 스레드는
        daemon 으로 퇴역시키고, 큐에 있던 요청과 새 요청은 기다리지 않게 한다. JiraClient 는
        회로차단기 시간이 지난 뒤 새 provider 를 만든다.
        """
        self._broken_reason = str(reason or "SSO provider 응답 없음")[:200]
        self._broken.set()
        timer = self._settling_timer
        if timer is not None:
            timer.cancel()
        while True:
            try:
                _prio, _seq, job = self._jobs.get_nowait()
            except queue.Empty:
                break
            if job is None:
                continue
            _fn, done, box = job
            box[1] = UpstreamUnavailable(self._broken_reason)
            done.set()
        # Also wake an idle owner (or one that finishes a timed-out startup later). Otherwise an
        # abandoned constructor/retired provider can retain its browser while waiting forever.
        try:
            self._jobs.put_nowait((-999, next(self._seq), None))
        except queue.Full:
            pass

    @staticmethod
    def _is_transport_error(exc):
        # Jira response bodies can contain words such as "timeout". They are
        # business/auth errors, never evidence that this browser owner died.
        if isinstance(exc, SessionExpired):
            return False
        from .web_forms import FormTransportUnavailable
        if isinstance(exc, FormTransportUnavailable):
            return exc.diagnostic.get("reason") in {"transport_timeout", "transport_failure"}
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return True
        try:
            from playwright._impl._errors import Error
        except ImportError:
            return False
        return isinstance(exc, Error)

    @staticmethod
    def _is_target_closed_error(exc):
        try:
            from playwright._impl._errors import TargetClosedError
        except ImportError:
            return False
        return isinstance(exc, TargetClosedError)

    def _submit(self, fn, priority=0, wait=None, *, may_commit=False, execution_timeout=None, lane="exclusive"):
        """fn 을 Playwright 전용 스레드에서 실행하고 결과/예외를 호출자 스레드로 반환.

        priority: -1=쓰기 · 0=사용자 요청(기본) · 1=백그라운드 갱신. 작은 값이 먼저다.
        단일 큐라 백그라운드 작업이 앞에 쌓이면 사용자의 다음 조회가 그만큼 늦어진다
        → 낮은 우선순위로 넣어 사용자 요청이 항상 앞지르게 한다. 쓰기는 그보다도 앞이다.
        """
        caller_cancelled = request_cancelled.get()
        if caller_cancelled is not None and caller_cancelled.is_set():
            raise RequestCancelled("Request cancelled before Jira dispatch")
        if self.broken:
            raise UpstreamUnavailable(self._broken_reason or "SSO provider 가 격리되었습니다.")
        if not self._thread.is_alive():
            self._mark_broken("SSO provider 스레드가 종료되었습니다.")
            raise UpstreamUnavailable(self._broken_reason)
        done = threading.Event()
        box = [None, None]   # [result, error]
        job_lock = threading.Lock()
        limit = execution_timeout if execution_timeout is not None else (
            wait if wait is not None else self.JOB_TIMEOUT)
        # Explicit caller budgets may cancel unstarted work. Upload size affects
        # execution_timeout only, never normal queue admission.
        queue_limit = min(wait, self.QUEUE_TIMEOUT) if wait is not None else None
        queue_deadline = _time.monotonic() + queue_limit if queue_limit is not None else None
        job_state = {"started": False, "started_at": None, "cancelled": False, "dispatched": False,
                     "finished": False, "settling_timer": None}

        async def execute():
            with job_lock:
                if job_state["cancelled"]:
                    return None
                if caller_cancelled is not None and caller_cancelled.is_set():
                    job_state["cancelled"] = True
                    raise RequestCancelled("Request cancelled before Jira dispatch")
                if queue_deadline is not None and _time.monotonic() >= queue_deadline:
                    job_state["cancelled"] = True
                    raise UpstreamBusy("Jira 요청이 밀려 대기 시간이 지났습니다. 잠시 후 다시 시도해 주세요.")
                job_state["started"] = True
                job_state["started_at"] = _time.monotonic()
            _execution_started()
            context = getattr(self, "_active_context", None)
            token = _job_context.set((self, context))
            users = getattr(self, "_context_users", None)
            if users is None:
                users = self._context_users = {}
            users[id(context)] = users.get(id(context), 0) + 1
            try:
                # Rebuild through JiraClient, after retiring this owner. Never
                # replace a browser underneath a concurrent dispatched mutation.
                if not self._browser.is_connected():
                    self._mark_broken("SSO 브라우저 연결이 종료되었습니다.")
                    raise UpstreamUnavailable(self._broken_reason)
                with job_lock:
                    if job_state["cancelled"] or self.broken:
                        raise UpstreamUnavailable("SSO 연결 복구가 중단되었습니다.")
                    if caller_cancelled is not None and caller_cancelled.is_set():
                        job_state["cancelled"] = True
                        raise RequestCancelled("Request cancelled before Jira dispatch")
                    job_state["dispatched"] = True
                value = await _await(fn())
                box[0] = value
                return value
            except BaseException as exc:
                box[1] = exc
                # Browser inspection stays on its owner thread. A completed
                # request timeout with a connected browser does not retire it.
                if self._is_target_closed_error(exc):
                    self._mark_broken("SSO 브라우저 컨텍스트가 종료되었습니다.")
                elif self._is_transport_error(exc):
                    try:
                        connected = self._browser.is_connected()
                    except Exception:
                        connected = None
                    if connected is False:
                        self._mark_broken("SSO 브라우저 연결이 종료되었습니다.")
                raise
            finally:
                _job_context.reset(token)
                users[id(context)] -= 1
                if not users[id(context)]:
                    del users[id(context)]
                    if context is not None and context is not self._active_context:
                        await self._close_retired_context(context)
                with job_lock:
                    job_state["finished"] = True
                    timer = job_state["settling_timer"]
                    if timer is not None:
                        timer.cancel()
                        if self._settling_timer is timer:
                            self._settling_timer = None
                    self._settling_changed(id(job_state), False)
                _execution_finished()

        owner_ref = weakref.ref(self)

        def retire_unfinished():
            owner = owner_ref()
            if owner is None:
                return
            with job_lock:
                if job_state["finished"] or owner.broken:
                    return
                # A caller deadline is suspicion; only an unfinished owner at
                # the end of the extra settling grace is retired automatically.
                owner._mark_broken("Jira 요청이 완료되지 않아 SSO 연결을 격리했습니다.")

        execute._sso_lane = lane
        operation = PendingUpstreamOperation(done, box)
        try:
            queued_item = (priority, next(self._seq), (execute, done, box))
            self._jobs.put_nowait(queued_item)
        except queue.Full:
            raise UpstreamBusy("Jira 요청이 많아 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요.") from None
        if self.broken:
            # Retirement may have raced the initial health check before this enqueue.
            self._mark_broken(self._broken_reason)
        # Default queue waits have no deadline. Explicit caller budgets still
        # cancel unstarted work; running work retains its independent deadline.
        queued_at = _time.monotonic()

        def remove_queued():
            with self._jobs.mutex:
                if queued_item in self._jobs.queue:
                    self._jobs.queue.remove(queued_item)
                    heapq.heapify(self._jobs.queue)
                    self._jobs.not_full.notify()

        while not done.wait(.05):
            with job_lock:
                if job_state["started"]:
                    break
                if caller_cancelled is not None and caller_cancelled.is_set():
                    job_state["cancelled"] = True
                    box[1] = RequestCancelled("Request cancelled before Jira dispatch")
                    remove_queued()
                    done.set()
                    break
            if queue_limit is not None and _time.monotonic() - queued_at >= queue_limit:
                break
        if not done.is_set():
            with job_lock:
                if not job_state["started"]:
                    job_state["cancelled"] = True
                    remove_queued()
                    if caller_cancelled is not None and caller_cancelled.is_set():
                        raise RequestCancelled("Request cancelled before Jira dispatch")
                    # A healthy upload or other foreground work may legitimately own the serial
                    # worker. Queue delay proves neither transport failure nor a possible commit.
                    # The owner checks this flag under the same lock before sending anything.
                    raise UpstreamBusy("Jira 요청이 밀려 대기 시간이 지났습니다. 잠시 후 다시 시도해 주세요.")
                remaining = max(0, limit - (_time.monotonic() - job_state["started_at"]))
            # Queue time must not consume the running operation's budget. Otherwise a request
            # starting just before its queue deadline would immediately retire a healthy worker.
            if not done.wait(remaining):
                with job_lock:
                    expired = not job_state["finished"]
                    dispatched = job_state["dispatched"]
                    if expired:
                        job_state["cancelled"] = True
                        self._settling_changed(id(job_state), True)
                        timer = threading.Timer(self.SETTLE_GRACE_SECONDS, retire_unfinished)
                        timer.daemon = True
                        self._settling_timer = job_state["settling_timer"] = timer
                        try:
                            timer.start()
                        except RuntimeError:
                            # Preserve the live write handle and occupied lane
                            # even when another observer thread is unavailable.
                            self._settling_timer = job_state["settling_timer"] = None
                if expired:
                    error = UpstreamUnavailable(
                        "Jira 요청의 완료를 기다리고 있습니다(%ds 초과). 입력을 보존하고 잠시 후 확인해 주세요."
                        % int(limit))
                    # Only an actually dispatched mutation can still commit.
                    if may_commit and dispatched:
                        error.pending_operation = operation
                    raise error
        if box[1] is not None:
            if self._is_transport_error(box[1]):
                raise UpstreamUnavailable(
                    "Jira/SSO 요청을 완료하지 못했습니다. 입력을 보존하고 잠시 후 확인해 주세요.")
            raise box[1]
        return box[0]

    @staticmethod
    async def _response_text(resp):
        try:
            return await response_body.read_text(resp, response_body.DIAGNOSTIC_BYTES)
        except Exception:
            return ""

    @staticmethod
    def _response_headers(resp):
        try:
            return {
                str(name or "").lower(): str(value or "")
                for name, value in (resp.headers or {}).items()
            }
        except Exception:
            return {}

    @staticmethod
    def _has_explicit_auth_denial(headers, body):
        """Return True only for response signals that explicitly describe authentication.

        Jira commonly uses the same HTTP 403 for an expired/anonymous SSO session and for a
        perfectly authenticated user who cannot see one issue.  A bare ``403`` or a body saying
        merely "no permission" is therefore deliberately *not* enough here.
        """
        denied_reason = headers.get("x-authentication-denied-reason", "")
        seraph_reason = headers.get("x-seraph-loginreason", "")
        challenge = headers.get("www-authenticate", "")
        location = headers.get("location", "")
        if denied_reason or challenge:
            return True
        if seraph_reason and seraph_reason.strip().upper() not in {"OK", "NONE"}:
            return True
        if re.search(r"(?:/login(?:\.jsp)?\b|/signin\b|/sso\b)", location, re.I):
            return True
        return bool(re.search(
            r'"authenticated"\s*:\s*false|"loginrequired"\s*:\s*true|'
            r'not\s+authenticated|authentication\s+(?:is\s+)?required|'
            r'authentication\s+(?:has\s+)?failed|session\s+(?:has\s+)?expired|'
            r'you\s+are\s+not\s+logged\s+in|anonymous\s+user|'
            r'(?:id|name)=["\']login-form["\']|\bos_username\b|/login\.jsp\b|'
            r'로그인(?:이|을)?\s*(?:필요|실패)|세션(?:이|은)?\s*만료',
            body or "",
            re.I,
        ))

    def _is_jira_issue_read_url(self, url):
        target, jira = urlsplit(url), urlsplit(self.base)
        same_origin = (target.scheme.lower(), target.netloc.lower()) == (
            jira.scheme.lower(), jira.netloc.lower())
        base_path = (jira.path or "").rstrip("/")
        target_path = target.path or "/"
        if base_path:
            if not (target_path == base_path or target_path.startswith(base_path + "/")):
                return False
            target_path = target_path[len(base_path):] or "/"
        # Only an issue-scoped read has the expected "this object is hidden from this user"
        # semantics.  A 403 from search/config/myself can describe a broader authentication or
        # application-access failure and must retain the normal recovery path.
        return same_origin and bool(re.match(
            r"^/rest/api/(?:2|latest)/issue/[^/]+(?:/|$)", target_path, re.I))

    async def _probe_jira_identity_after_403(self, failed_url):
        """Return True(alive), False(expired), or None(transport/response unknown).

        This runs inside the provider's Playwright owner thread, so it calls the request context
        directly rather than recursively enqueueing ``get_json``.  A successful ``/myself`` must
        contain a concrete Jira identity; a proxy/login HTML response with HTTP 200 is unknown.
        """
        if not self._is_jira_issue_read_url(failed_url):
            return None
        try:
            probe = await _await(self._context.request.get(
                self.base + "/rest/api/2/myself", timeout=self.AUTH_PROBE_TIMEOUT_MS))
        except Exception:
            return None
        async with _async_response_body(probe):
            if probe.status in (401, 403):
                return False
            if probe.status != 200:
                return None
            try:
                raw = await response_body.read_json(probe, response_body.IDENTITY_BYTES)
            except Exception:
                return None
            if not isinstance(raw, dict):
                return None
            identity = raw.get("name") or raw.get("key") or raw.get("accountId") or ""
            return bool(identity and "anonymous" not in str(identity).lower())

    async def _raise_read_access_error(self, resp, path, url, *, quiet=False, label="GET"):
        """Classify a Jira read denial without turning every per-ticket 403 into logout.

        401 and explicit authentication signals retain the existing recovery path.  An otherwise
        ambiguous Jira 403 becomes a permission error only after a direct identity probe proves
        that the same browser session is still authenticated.  If that proof cannot be obtained,
        fail closed as ``SessionExpired``; the app-level handler performs its own tri-state probe
        and converts a transport-unknown result to a retryable 503 rather than opening login.
        """
        body = await self._response_text(resp)
        headers = self._response_headers(resp)
        auth_hint = self._has_explicit_auth_denial(headers, body)
        reason = (headers.get("x-authentication-denied-reason")
                  or headers.get("x-seraph-loginreason") or "")
        session_alive = None
        if resp.status == 403 and not auth_hint:
            session_alive = await self._probe_jira_identity_after_403(url)
        if resp.status == 403 and session_alive is True:
            if not quiet:
                _auth_log(f"[permission] {label} 403 {path}")
            # This class is intentionally outside SessionExpired: the global auth handler must
            # not probe /myself a second time or turn an issue visibility denial into 502/login.
            raise PermissionDenied(path, body)
        if not quiet:
            suffix = f" [{reason}]" if reason else ""
            _auth_log(f"[auth] {label} {resp.status} {path}{suffix}")
        detail = reason or (
            "인증 세션이 만료되었습니다." if session_alive is False or auth_hint
            else "인증 상태를 확인하지 못했습니다.")
        raise SessionExpired(f"HTTP {resp.status} on {path} — {detail}")

    async def _fetch(self, path, params, as_text, quiet=False):
        # Playwright 스레드에서 실행 — body 추출(json()/text())도 반드시 이 스레드에서.
        # path 가 절대 URL(http…)이면 그대로(Confluence 등 별도 호스트), 아니면 jira base + path.
        url = path if path.startswith(("http://", "https://")) else self.base + path
        async with _async_response_body(self._context.request.get(
                url, params=params or {}, timeout=self.REQUEST_TIMEOUT_MS)) as resp:
            if resp.status in (401, 403):
                await self._raise_read_access_error(resp, path, url, quiet=quiet)
            if not as_text and unsupported_comment_detail(url, resp.status):
                raise UpstreamError(resp.status, path, await self._response_text(resp))
            if resp.status == 429 or resp.status >= 500:
                raise UpstreamUnavailable(f"HTTP {resp.status} on {path} — Jira 서버 응답 오류")
            return await response_body.read_text(resp) if as_text else await response_body.read_json(resp)

    def get_json(self, path, params=None, priority=None, quiet=False):
        if priority is None:
            priority = upstream_priority()      # 백그라운드 갱신은 사용자 요청 뒤로
        lane = "interactive" if priority <= PRIO_WRITE else "read"
        if urlsplit(path).path.rstrip("/").endswith("/rest/api/2/myself"):
            lane = "probe"
        return self._submit(lambda: self._fetch(path, params, False, quiet=quiet), priority, lane=lane)

    async def _xsrf_cookie(self, url):
        """이 도메인의 XSRF 토큰 쿠키 값(없으면 None). 멀티파트는 이 값을 쿼리로도 보내야 한다."""
        try:
            for c in await _await(self._context.cookies(url)):
                if c.get("name") in ("atl.xsrf.token", "atlassian.xsrf.token") and c.get("value"):
                    return c["value"]
        except Exception:
            pass
        return None

    async def _xsrf_headers(self, url, multipart=False):
        """이 URL(도메인)에 맞는 XSRF 쓰기 헤더. multipart=True 면 Content-Type 을 뺀다
        (멀티파트 인코더가 boundary 와 함께 직접 지정 — 여기서 넣으면 boundary 누락).

        Bitbucket DC 의 XSRF 는 **Origin/Referer 로 same-origin 을 검증**한다. 그리고
        no-check 헤더는 '비브라우저 클라이언트' 에만 적용되고, **세션 쿠키를 든 브라우저 요청은
        무시**한다(실측: BITBUCKETSESSIONID 보유 + no-check 만으론 'XSRF check failed').
        우리 요청은 SSO 세션 쿠키를 들고 나가므로 브라우저 요청으로 분류된다 →
        **Origin/Referer 를 서비스 base 로 붙여 same-origin 으로 통과**시킨다.

        · Origin/Referer = 대상 URL 의 origin(scheme://host[:port])  ← Bitbucket 검색의 핵심
        · X-Atlassian-Token: no-check + (있으면) atl.xsrf.token echo  ← Jira/Confluence·비브라우저용
        · X-Requested-With: XMLHttpRequest
        """
        from urllib.parse import urlsplit
        from .base import MULTIPART_HEADERS
        u = urlsplit(url)
        origin = f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else None
        headers = dict(MULTIPART_HEADERS if multipart else WRITE_HEADERS)
        headers["X-Requested-With"] = "XMLHttpRequest"
        if origin:
            headers["Origin"] = origin
            headers["Referer"] = origin + "/"     # same-origin 판정용(경로는 무관)
        tok = await self._xsrf_cookie(url)
        if tok:
            headers["X-Atlassian-Token"] = tok        # 쿠키가 있으면 double-submit 도
        return headers

    async def _write(self, method, path, json_body, params, want_json=True):
        """쓰기(POST/PUT/DELETE) 공통 — XSRF 헤더 + JSON 명시 직렬화 + 진단 예외.
        편집 기능이 전부 이 경로를 탄다. 제품(Jira/Confluence/Bitbucket) 구분 없이 동일."""
        import json as _json
        from app.auth.issue_create import check_create_body, is_issue_create, log_create_response
        check_create_body(method, path, json_body)
        url = path if path.startswith(("http://", "https://")) else self.base + path
        fn = getattr(self._context.request, method)     # post/put/delete
        kw = {"params": params or {}, "headers": await _await(self._xsrf_headers(url)), "timeout": self.REQUEST_TIMEOUT_MS}
        if json_body is not None:
            kw["data"] = _json.dumps(json_body)          # data=dict 인코딩 어긋남 방지 → 명시 직렬화
        async with _async_response_body(fn(url, **kw)) as resp:
            if resp.status >= 400:
                # ★ 401 도 **본문을 읽고 나서** 판단한다. 예전엔 본문 없이 '세션 만료' 로 단정했는데,
                #   첨부 업로드의 401 은 XSRF 거절일 때도 있어(Jira 는 이유를 본문에 적는다)
                #   화면에는 '401 저장 실패' 만 뜨고 진짜 이유는 아무 데도 안 남았다.
                try:
                    body = await response_body.read_text(resp, response_body.DIAGNOSTIC_BYTES)
                except Exception:
                    body = ""
                hdrs = ""
                try:
                    # Jira 는 XSRF 거절을 이 헤더로도 알린다(본문이 HTML 이라 안 읽힐 때가 있다).
                    xa = resp.headers.get("x-authentication-denied-reason") or ""
                    if xa:
                        hdrs = f" [{xa}]"
                except Exception:
                    pass
                if is_issue_create(method, path):
                    log_create_response(method, path, json_body, resp.status, body)
                else:
                    print(f"[upload] HTTP {resp.status} {path}{hdrs} :: {(body or '')[:300]}",
                          file=sys.stderr, flush=True)
                if resp.status == 401:
                    raise SessionExpired(
                        f"HTTP 401 on {path}{hdrs} — {(body or '세션 만료 가능. login 재실행.')[:200]}")
                if resp.status >= 500:
                    raise UpstreamUnavailable(
                        f"HTTP {resp.status} on {path} — {(body or 'Jira 서버 응답 오류')[:200]}")
                raise UpstreamError(resp.status, path, body)
            if not want_json:
                return resp.status
            try:
                return await response_body.read_json(resp)
            except (ValueError, UnicodeError):
                return {}                                    # 204 No Content 등

    # 쓰기는 **무조건 큐 맨 앞**이다. 읽기가 앞에 쌓여 있으면 그만큼 늦어지고, 늦어지다
    # 타임아웃에 걸리면 사용자가 쓴 글이 그대로 사라진다(스레드 로컬 우선순위와 무관하게 고정).
    def post_json(self, path, json_body=None, params=None):
        return self._submit(
            lambda: self._write("post", path, json_body, params), PRIO_WRITE,
            may_commit=True, lane="write")

    def put_json(self, path, json_body=None, params=None):
        return self._submit(
            lambda: self._write("put", path, json_body, params), PRIO_WRITE,
            may_commit=True, lane="write")

    def delete(self, path, params=None):
        return self._submit(lambda: self._write("delete", path, None, params, want_json=False),
                            PRIO_WRITE, may_commit=True, lane="write")

    async def _write_multipart(self, path, field, filename, data, content_type):
        """멀티파트 단일 파일 업로드 — Playwright context.request.post(multipart=...).
        multipart 는 필드명→{name,mimeType,buffer} dict. XSRF 는 Content-Type 없는 헤더로."""
        url = path if path.startswith(("http://", "https://")) else self.base + path
        body = {field: {"name": filename,
                        "mimeType": content_type or "application/octet-stream",
                        "buffer": data}}
        # ★ Jira 의 **멀티파트** XSRF 는 헤더가 아니라 **쿼리 파라미터 atl_token** 을 본다.
        #   업로드는 파일 본문을 다 읽기 전에 통과 여부를 정해야 해서, 폼 필드가 아닌 URL 에서
        #   토큰을 찾는다. 그래서 JSON 쓰기(코멘트 등)는 멀쩡한데 첨부만 'XSRF check failed' 였다.
        #   토큰 쿠키가 없으면(비브라우저 세션) 파라미터 없이 no-check 만으로 간다.
        tok = await self._xsrf_cookie(url)
        params = {"atl_token": tok} if tok else {}
        # ★ Playwright 의 request 타임아웃 기본값은 **30초**다. 12MB 짜리 첨부가 사내망에서
        #   그 안에 안 올라가 'Timeout 30000ms exceeded' 로 죽었다(리포트된 버그).
        #   업로드 시간은 파일 크기에 비례하므로 크기로 정한다 — 최소 2분, 1MB 당 +20초,
        #   상한 15분. 실행 예산은 여기에 맞추되 큐 대기는 QUEUE_TIMEOUT으로 따로 제한한다.
        up_timeout = self._upload_timeout_ms(len(data or b""))
        async with AsyncExitStack() as responses:
            resp = await responses.enter_async_context(_async_response_body(self._context.request.post(
                url, multipart=body, params=params, timeout=up_timeout,
                headers=await _await(self._xsrf_headers(url, multipart=True)))))
            if resp.status in (401, 403, 404):
                # 한 번은 **순수 no-check 로만** 다시 던져 본다.
                # 우리 기본 헤더는 브라우저처럼 보이게 꾸민다(Origin/Referer/XHR + 쿠키의 xsrf 토큰 echo).
                # Bitbucket 검색이 그래야 통과해서 그렇게 맞춰 뒀는데, Jira 의 첨부 업로드는 반대로
                # **비브라우저 클라이언트**로 보일 때(no-check 만 있을 때) 통과하는 구성이 있다.
                # 둘 중 무엇이 맞는지는 인스턴스 설정이 정하므로, 실패했을 때만 다른 쪽으로 한 번 더 본다.
                from .base import MULTIPART_HEADERS
                print(f"[upload] {resp.status} — no-check 단독 헤더로 1회 재시도: {path}",
                      file=sys.stderr, flush=True)
                await responses.aclose()  # Release the rejected body before dispatching the retry.
                resp = await responses.enter_async_context(_async_response_body(self._context.request.post(
                    url, multipart=body, timeout=up_timeout, headers=dict(MULTIPART_HEADERS))))
            if resp.status >= 400:
                # ★ 401 도 **본문을 읽고 나서** 판단한다. 예전엔 본문 없이 '세션 만료' 로 단정했는데,
                #   첨부 업로드의 401 은 XSRF 거절일 때도 있어(Jira 는 이유를 본문에 적는다)
                #   화면에는 '401 저장 실패' 만 뜨고 진짜 이유는 아무 데도 안 남았다.
                try:
                    body = await response_body.read_text(resp, response_body.DIAGNOSTIC_BYTES)
                except Exception:
                    body = ""
                hdrs = ""
                try:
                    # Jira 는 XSRF 거절을 이 헤더로도 알린다(본문이 HTML 이라 안 읽힐 때가 있다).
                    xa = resp.headers.get("x-authentication-denied-reason") or ""
                    if xa:
                        hdrs = f" [{xa}]"
                except Exception:
                    pass
                print(f"[upload] HTTP {resp.status} {path}{hdrs} :: {(body or '')[:300]}",
                      file=sys.stderr, flush=True)
                if resp.status == 401:
                    raise SessionExpired(
                        f"HTTP 401 on {path}{hdrs} — {(body or '세션 만료 가능. login 재실행.')[:200]}")
                if resp.status >= 500:
                    raise UpstreamUnavailable(
                        f"HTTP {resp.status} on {path} — {(body or 'Jira 서버 응답 오류')[:200]}")
                raise UpstreamError(resp.status, path, body)
            try:
                return await response_body.read_json(resp)
            except (ValueError, UnicodeError):
                return {}

    @staticmethod
    def _upload_timeout_ms(size_bytes):
        """업로드 타임아웃(ms) — 크기에 비례. 최소 2분, 1MB 당 +20초, 상한 15분.
        (사내망 업로드는 느리다: 12MB 가 30초를 넘겨 기본값에 걸렸다.)"""
        mb = max(0, int(size_bytes or 0)) / (1024 * 1024)
        return int(min(15 * 60_000, 120_000 + mb * 20_000))

    def post_multipart(self, path, filename, data, content_type=None, field="file", params=None):
        # params 는 첨부 업로드에선 쓰지 않으나 인터페이스 통일용으로 받는다.
        # Uploads queue normally, with a size-dependent execution budget.
        return self._submit(lambda: self._write_multipart(path, field, filename, data, content_type),
                            PRIO_WRITE,
                            execution_timeout=self._upload_timeout_ms(len(data or b"")) / 1000 + 30,
                            may_commit=True, lane="write")

    def get_text(self, path, params=None):
        priority = upstream_priority()
        return self._submit(lambda: self._fetch(path, params, True), priority,
                            lane="interactive" if priority <= PRIO_WRITE else "read")

    def web_form(self, path, fields=None, *, may_commit=False):
        from .web_forms import FormTransportUnavailable, check_html_size, form_request, form_response, identity_response
        url, headers, body = form_request(self.base, path, fields, may_commit)

        async def do():
            async def identity_probe():
                try:
                    async with _async_response_body(self._context.request.get(
                            self.base + "/rest/api/2/myself", timeout=self.AUTH_PROBE_TIMEOUT_MS,
                            max_redirects=0, max_retries=0)) as response:
                        return identity_response(response.status,
                                                 await response_body.read_json(response, response_body.IDENTITY_BYTES)
                                                 if response.status == 200 else None)
                except Exception:
                    return None

            try:
                async with _async_response_body(self._context.request.fetch(
                        url, method="GET" if body is None else "POST", data=body, headers=headers,
                        timeout=self.REQUEST_TIMEOUT_MS, max_redirects=0, max_retries=0)) as response:
                    length = response.headers.get("content-length", "")
                    if length.isdigit():
                        check_html_size(int(length))
                    identity = await identity_probe() if response.status == 403 else None
                    return form_response(self.base, response.status, response.headers,
                                         await _await(response.body()), lambda: identity)
            except (SessionExpired, PermissionDenied, UpstreamUnavailable):
                raise
            except Exception as exc:
                # _submit logs/retire decisions must never contain a form URL/token/body.
                if self._is_target_closed_error(exc):
                    self._mark_broken("SSO 브라우저 컨텍스트가 종료되었습니다.")
                raise FormTransportUnavailable(timeout=self._is_transport_error(exc)) from None

        return self._submit(do, PRIO_WRITE if body is not None else upstream_priority(),
                            may_commit=may_commit, lane="write" if body is not None else "read")

    async def _fetch_bytes(self, path, params):
        # 이미지/첨부 프록시 — 인증된 브라우저 컨텍스트로 받아 바이트 반환. 절대 URL 도 허용.
        url = path if path.startswith(("http://", "https://")) else self.base + path
        async with _async_response_body(self._context.request.get(
                url, params=params or {}, timeout=self.REQUEST_TIMEOUT_MS)) as resp:
            if resp.status in (401, 403):
                await self._raise_read_access_error(resp, path, url, label="GET(bytes)")
            if resp.status == 429 or resp.status >= 500:
                raise UpstreamUnavailable(f"HTTP {resp.status} on {path} — Jira 서버 응답 오류")
            return await response_body.read_bytes(resp), resp.headers.get("content-type")

    def _diag_write(self, url):
        """[dev 진단] 이 URL 에 대해 실제로 보낼 XSRF 헤더 + 그 도메인 쿠키 이름들.
        값은 마스킹. atl.xsrf.token 이 있는지, 어떤 X-Atlassian-Token 을 보내는지 확인용."""
        async def do():
            names, xsrf_cookie = [], None
            try:
                for c in await _await(self._context.cookies(url)):
                    nm = c.get("name", "")
                    names.append(nm)
                    if nm in ("atl.xsrf.token", "atlassian.xsrf.token"):
                        xsrf_cookie = nm
            except Exception as e:
                return {"error": f"cookies() 실패: {e}"}
            h = await _await(self._xsrf_headers(url))
            token = h.get("X-Atlassian-Token", "")
            return {"url": url, "cookie_names": names,
                    "xsrf_cookie_found": xsrf_cookie or "(없음)",
                    "X-Atlassian-Token 전송값": ("no-check" if token == "no-check"
                                                else f"토큰({len(token)}자)" if token else "(없음)"),
                    "X-Requested-With": h.get("X-Requested-With", "(없음)"),
                    "Origin": h.get("Origin", "(없음)"),
                    "Referer": h.get("Referer", "(없음)")}
        return self._submit(do)

    def get_bytes(self, path, params=None):
        return self._submit(lambda: self._fetch_bytes(path, params), lane="read")

    def storage_state_snapshot(self):
        """Capture the current rolling cookies on the Playwright owner thread.

        BrowserContext objects are not thread-safe.  The caller may persist the returned plain
        dict, but must generation-fence it against a concurrent login/provider replacement.
        """
        async def capture():
            if self._closed.is_set() or self._broken.is_set():
                raise UpstreamUnavailable("SSO provider가 교체되어 세션 상태 저장을 건너뜁니다.")
            return await _async_login_state(self._context)

        return self._submit(capture, PRIO_BACKGROUND, lane="maintenance")

    def renew_silent(self, targets, save_cb=None):
        """**창을 띄우지 않고** 세션을 되살린다 — 리다이렉트만으로 끝나는 흔한 경우를 위해서다.

        provider 컨텍스트는 **headless** 라, 여기서 실제 페이지를 열어 서비스로 이동하면
        앱→IdP→앱 리다이렉트 체인(JS·meta-refresh 포함)이 화면에 아무것도 안 뜨고 끝난다.
        `context.request.get`(다른 곳의 '조용한 시도')은 **HTTP 30x 만** 따라가 SSO 의
        JS/meta 리다이렉트를 놓치고 자주 실패한다 → 그때마다 사용자에게 창이 떴다.
        이 메서드는 진짜 페이지 네비게이션이라 그 체인을 완주한다. IdP 세션이 아직 살아 있으면
        사람은 아무것도 안 보고 인증이 갱신된다. 로그인 폼이 떠야 하는(사람 입력이 필요한)
        경우에는 갱신이 안 되고 False → 호출부가 그제서야 보이는 창을 연다.

        targets: [(base, [probe_path…]), …]. 하나라도 새로 인증되면 갱신된 storage_state 를
        save_cb(state) 로 넘긴다(디스크 저장은 호출부 몫). 반환: 새로 인증된 게 있으면 True.
        """
        async def do():
            original = self._context
            candidate = page = None
            renewed = False
            try:
                for base, paths in (targets or []):
                    b = (base or "").rstrip("/")
                    if not b:
                        continue
                    target = candidate or original
                    if (await _async_service_probe(target, b, paths))[0]:
                        renewed = True               # 앱 창만 오래된 쿠키를 가진 경우에도 성공
                        continue                     # 이미 살아 있으면 건드리지 않는다
                    if candidate is None:
                        state = await _async_login_state(original)
                        options = {"storage_state": {"cookies": state["cookies"], "origins": state.get("origins", [])}}
                        if self._ua:
                            options["user_agent"] = self._ua
                        candidate = await _await(self._browser.new_context(**options))
                        candidate._ltm_auth_origins = set(state.get("authOrigins", []))
                        page = await _await(candidate.new_page())
                        observe_login_page(page)
                    try:
                        await _await(page.goto(b, wait_until="domcontentloaded", timeout=10000))
                        try:
                            await _await(page.wait_for_load_state("networkidle", timeout=2000))
                        except Exception:
                            pass                     # 아이들 안 돼도 아래 프로브로 판정
                    except Exception:
                        continue
                    if (await _async_service_probe(candidate, b, paths))[0]:
                        renewed = True
            finally:
                if page is not None:
                    try:
                        await _await(page.close())
                    except Exception:
                        pass
                if candidate is not None:
                    if renewed:
                        # New jobs use the verified jar. In-flight reads keep
                        # their original context and cannot roll its cookies back.
                        self._context = candidate
                    elif candidate is not original:
                        await self._close_retired_context(candidate)
            if renewed and save_cb:
                try:
                    save_cb(await _async_login_state(candidate or original))
                except Exception:
                    pass
            return renewed

        # 주기 유지 작업은 사용자 읽기/쓰기를 앞지르지 않는다. 명시적 로그인만 호출자가
        # write_upstream을 사용하고, 백그라운드 coordinator는 background_upstream을 쓴다.
        return self._submit(do, upstream_priority(), execution_timeout=self.RENEW_TIMEOUT, lane="maintenance")

    def close(self):
        """퇴역은 즉시 반환한다. 멎은 Playwright 호출 때문에 로그인/종료까지 멎으면 안 된다."""
        try:
            self._closed.set()
            self._mark_broken("SSO provider 가 교체되었습니다.")
            self._thread.join(timeout=0.2)
        except Exception:
            pass


async def _async_service_probe(context, base, paths):
    last = "응답 없음"
    for path in paths:
        try:
            async with _async_response_body(context.request.get(base.rstrip("/") + path, timeout=5000)) as response:
                if response.status == 200 and _extract_user(
                        await response_body.read_json(response, response_body.IDENTITY_BYTES)):
                    return True, "인증됨"
                last = "HTTP %s" % response.status
        except Exception:
            last = "인증 확인 실패"
    return False, last


def service_probe(context, base, paths):
    """서비스(Jira/Confluence/Bitbucket) 인증 상태를 진단 — (ok, 이유문자열).

    SSO 쿠키는 **도메인별**이라 서비스마다 따로 로그인해야 한다.
    실패 원인을 구분해 로그로 남긴다(미인증 401 · SSO 리다이렉트 미완료 · 경로 문제).
    """
    b = (base or "").rstrip("/")
    if not b:
        return False, "base 미설정"
    last = "응답 없음"
    for path in paths:
        try:
            resp = context.request.get(b + path, timeout=5000)
        except Exception as e:
            last = f"{path}: 요청 실패({e})"
            continue
        with _response_body(resp):
            st = resp.status
            if st == 200:
                try:
                    import json
                    body = json.loads(response_body.read_bytes_sync(resp, response_body.IDENTITY_BYTES))
                except Exception:
                    last = f"{path}: 200(로그인 페이지 HTML=미인증)"
                    continue
                # 응답 형태가 서비스마다 다르다 — 사용자 식별자가 잡히면 인증으로 본다
                name = _extract_user(body)
                if name:
                    return True, f"인증됨({name})"
                last = f"{path}: 200 이나 사용자 없음"
            elif st in (401, 403):
                last = f"{path}: {st}(인증 필요)"
            elif st in (301, 302, 303, 307, 308):
                last = f"{path}: {st}(SSO 리다이렉트 미완료)"
            else:
                last = f"{path}: HTTP {st}"
    return False, last


def _extract_user(body):
    """다양한 응답에서 사용자 식별자를 뽑는다(Jira myself · Confluence current · Bitbucket users)."""
    if isinstance(body, dict):
        for k in ("name", "username", "userKey", "accountId", "key", "slug"):
            v = body.get(k)
            if v and v != "anonymous":
                return v
        vals = body.get("values")               # Bitbucket users?limit=1 → {values:[{...}]}
        if isinstance(vals, list) and vals:
            return _extract_user(vals[0])
    return None


def conf_authed(context, base):
    return service_probe(context, base,
                         ["/rest/api/user/current", "/rest/api/user/current.json"])[0]


def _authed(context, base):
    """현재 컨텍스트가 인증됐는지 — /myself 200 + name(비익명) 이면 True."""
    try:
        with _response_body(context.request.get(base + "/rest/api/2/myself")) as resp:
            if resp.status == 200:
                import json
                body = json.loads(response_body.read_bytes_sync(resp, response_body.IDENTITY_BYTES))
                name = body.get("name") or body.get("key")
                return bool(name) and name != "anonymous"
    except Exception:
        pass
    return False


def login(base, store, service="jira"):
    """[CLI] headed Chromium 으로 수동 SSO 로그인 후 세션 저장 (터미널 Enter 대기)."""
    from playwright.sync_api import sync_playwright
    base = base.rstrip("/")
    with sync_playwright() as p:
        browser = _launch(p, headless=False)
        context = browser.new_context()
        page = context.new_page()
        observe_login_page(page)
        page.goto(base, wait_until="domcontentloaded")
        input(">>> 사내 SSO/인증서 로그인을 끝까지 완료한 뒤, 이 창에서 Enter: ")
        store.save(service, login_state(context))
        browser.close()
        print(f"세션 저장 완료: {store.path(service)}")


def _login_attempt(p, base, store, service, headless, timeout, poll, paths=None):
    """브라우저 하나 띄워 로그인 완료(폴링)를 기다린다 → 성공하면 세션 저장하고 True.
    headless=True 면 **창이 안 뜬다** — 사내 인증이 클라이언트 인증서로 자동 처리되는 환경에선
    이걸로 충분해 사용자는 창을 아예 못 본다."""
    import time
    browser = _launch(p, headless=headless)
    try:
        context = browser.new_context()
        page = context.new_page()
        observe_login_page(page)
        page.goto(base, wait_until="domcontentloaded")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if service_probe(context, base, paths or ["/rest/api/2/myself"])[0]:
                store.save(service, login_state(context))
                return True
            time.sleep(poll)
        return False
    finally:
        try:
            browser.close()
        except Exception:
            pass


#: 창 없이(headless) cert 자동 인증을 기다리는 시간. 인증서 자동 선택이면 리다이렉트 몇 초면 끝난다.
#: 이 안에 안 되면 '사람 입력이 필요한 로그인' 으로 보고 보이는 창으로 넘어간다.
HEADLESS_LOGIN_SECS = 35


def login_wait(base, store, service="jira", timeout=300, poll=2.0, paths=None, *, interactive=False):
    """[웹/자동] SSO 로그인 완료를 폴링으로 감지해 세션 저장.

    ★ **먼저 창 없이(headless)** 시도한다 — 사내 SSO 가 로컬 인증서로 자동 인증되면 창이
    아예 안 뜬다. 그 안에 안 끝나면(=사람이 직접 입력해야 하면) 그제서야 보이는 창을 연다.
    interactive=True는 명시적 재인증이므로 headless 단계를 생략하고 창부터 연다.
    반환: 성공 True / 타임아웃 False.
    """
    from playwright.sync_api import sync_playwright
    base = base.rstrip("/")
    with sync_playwright() as p:
        # ① 창 없이 — 인증서 자동이면 여기서 끝(사용자는 아무 창도 못 본다).
        if not interactive and _login_attempt(p, base, store, service, headless=True,
                          timeout=min(HEADLESS_LOGIN_SECS, timeout), poll=poll, paths=paths):
            return True
        # ② 자동으로 안 됐다 → 사람 입력이 필요하니 보이는 창을 연다.
        # 세션 저장은 _login_attempt 안에서 그 서비스 것만 한다(파일 통째 덮어쓰기 방지).
        return _login_attempt(p, base, store, service, headless=False, timeout=timeout, poll=poll, paths=paths)


if __name__ == "__main__":
    from app.infra.settings import get_settings
    s = get_settings()
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        from .sso_store import SsoStore
        login(s.jira_base, SsoStore(s.jira_state_path, {
            "jira": s.jira_base, "confluence": s.confluence_base, "bitbucket": s.bitbucket_base}))
    else:
        print("사용: python -m app.auth.sso_session login")
