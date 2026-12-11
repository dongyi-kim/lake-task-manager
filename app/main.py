
"""
Lake Task Manager — FastAPI 진입점.
- /api/wbs            : 기능1 WBS Dashboard (wbs_config.yaml + Jira Epic 진척률, 캐시)
- /api/vit            : 기능2 PMO_VIT 현안 (모듈별 그룹 + 직계 하위 티켓 + 자손 트리/코멘트 lazy)
- /api/workload       : 기능3 인력 워크로드 (모듈별 인력 진행중/최근7일 완료 수)
- /api/workload/{user}: 기능3 인력 상세 (진행중/최근7일 완료 티켓 리스트 — 프론트 [+] 확장)
- /api/activity/{user}: 인력 최근 Jira/Confluence 활동 요약 (캐시, 현재 UI 미사용/보존)
- /api/health         : 헬스체크
- /api/refresh        : 캐시 무효화(수동 갱신)
- /                   : 정적 프론트 (app/static)

JIRA_ENV=mock 이면 Jira 없이 결정적 데이터로 전체가 구동된다.
"""

import os
import sys
import threading
from functools import partial
from typing import Literal

import anyio

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.auth.base import (MutationOutcomeUnknown, PermissionDenied, QueryStateChanged, RequestCancelled, SessionExpired, UpstreamBusy,
                           UpstreamUnavailable, UpstreamResponseTooLarge)
from app.auth.sso_session import active_sso_executions
from app.infra.cache import Cache, CacheReadPolicyError
from app.infra.cache_policy import CachePolicy, CacheHeadersMiddleware
from app.infra.request_admission import RequestAdmissionMiddleware
from app.infra.resource_pressure import resource_pressure
from app.jira.jira_client import JiraClient
from app.infra.settings import STATIC_DIR, get_settings, load_people
from app.routes.dashboards import build_dashboard_router
from app.routes.mytasks import build_mytasks_router
from app.routes.tracking import build_tracking_router
from app.routes.resources import build_resource_router
from app.routes.confluence import build_confluence_router
from app.routes.confluence_download import build_confluence_download_router
from app.routes.confluence_authoring import build_confluence_authoring_router
from app.routes.ticket_commands import (
    FieldsBody as _FieldsBody,
    build_ticket_command_router,
    update_fields_response,
)
from app.routes.tickets import build_ticket_router


app = FastAPI(title="Lake Task Manager")

_settings = get_settings()
_cache = Cache(_settings.cache_db_path, dead_ttl=_settings.cache_dead_ttl_seconds)
_cache.configure(_settings.cache_policy, _settings.policy_revision)
app.add_middleware(CacheHeadersMiddleware, cache=_cache)
# Starlette installs the most recently added middleware outside earlier ones:
# refuse overload before query/body parsing, cache policy or sync worker queues.
_http_activity = {"http": 0}
app.add_middleware(RequestAdmissionMiddleware, pressure_check=resource_pressure.check, activity=_http_activity)
_cache.purge()      # 시작 시 1회 — 지난 실행에서 쌓인 죽은 캐시 행·오래된 스냅샷 정리(디스크 안정화)
_client = JiraClient(_settings, _cache)
_client._wire_cache()      # 캐시에 재검증 규칙·회로차단기 연결(호출부는 그대로)

# UI·MCP·트레이의 명시적 로그인을 합친다. run.py가 요청을 자기 브라우저 스레드에서 소비한다.
from app.auth.login_requests import LoginRequests
_login_requests = LoginRequests()
_login_requested = _login_requests.requested

# ── 앱 창 제어 브리지 (단일 인스턴스 실행) ──────────────────────────────────
# 창은 run.py 가 소유(Playwright)하지만, "이미 떠 있으면 포커스 / 없으면 새 창" 판정과
# 재실행 신호의 **단일 원천은 백엔드**다. run.py 가 open hook 을 등록하고 창 수를 보고하며,
# 창 스레드는 focus 요청을 자기 스레드에서 폴링해 bring_to_front 한다(Playwright 는 스레드 고정이라
# 다른 스레드에서 창을 못 만진다 — 그래서 이벤트만 넘기고 실제 조작은 창 루프가 한다).
_app_ctrl = {"open_hook": None, "restart_hook": None, "quit_hook": None, "hotkey_hook": None, "live": 0,
             "focus": threading.Event(), "lock": threading.Lock(), "quit_pending": False}
_runtime_health_hook = None


def set_runtime_health_hook(fn):
    """Launcher supplies an in-memory snapshot; this must never perform I/O or wait."""
    global _runtime_health_hook
    _runtime_health_hook = fn


def set_open_window_hook(fn):
    """run.py(_run_tray)가 '새 앱 창 열기' 동작을 등록."""
    _app_ctrl["open_hook"] = fn


def set_restart_hook(fn):
    """run.py(_run_tray)가 '업데이트 후 재시작' 동작을 등록(트레이 메뉴와 동일 경로)."""
    _app_ctrl["restart_hook"] = fn


def request_restart():
    """UI '업데이트' 버튼 → 트레이의 업데이트+재시작을 트리거. 반환 action: restart | none."""
    hook = _app_ctrl["restart_hook"]
    if not hook:
        return {"action": "none"}         # 트레이 모드가 아니면 스스로 재시작할 수 없다
    try:
        hook()
        return {"action": "restart"}
    except Exception:
        return {"action": "error"}


def set_quit_hook(fn):
    """run.py(_run_tray)가 '조용히 종료(재시작 없이)' 동작을 등록 — 트레이 [종료]와 동일 경로.
    새 인스턴스(run.bat)가 '옛 버전이 떠 있으니 너는 빠져라' 로 부를 때 쓴다."""
    _app_ctrl["quit_hook"] = fn


def set_hotkey_hook(fn):
    """run.py(_run_tray)가 '빠른 열기 단축키 재등록' 동작을 등록 — 설정에서 조합을 바꾸면 즉시 반영."""
    _app_ctrl["hotkey_hook"] = fn


def request_quit():
    """이 인스턴스를 **깨끗하게 종료**시킨다(재시작 없이). 새 인스턴스가 이어받는다.
    반환 action: quit | none. 실제 종료는 hook 이 별도 스레드에서 처리(응답을 먼저 보낸 뒤 종료)."""
    hook = _app_ctrl["quit_hook"]
    if not hook:
        return {"action": "none"}         # 트레이 모드가 아니면(창만) 스스로 못 끈다
    with _app_ctrl["lock"]:
        if _app_ctrl["quit_pending"]:
            return {"action": "quit"}
        _app_ctrl["quit_pending"] = True
    try:
        # 응답 먼저 돌려주고 잠깐 뒤 종료 — 호출자(새 run.py)가 200 을 받고 포트 해제를 기다린다.
        def _later():
            import time as _t
            _t.sleep(0.4)
            try:
                hook()
            except Exception:
                pass
            finally:
                with _app_ctrl["lock"]:
                    _app_ctrl["quit_pending"] = False
        threading.Thread(target=_later, name="app-quit", daemon=True).start()
        return {"action": "quit"}
    except Exception:
        with _app_ctrl["lock"]:
            _app_ctrl["quit_pending"] = False
        return {"action": "error"}


def note_window_opened():
    with _app_ctrl["lock"]:
        _app_ctrl["live"] += 1


def note_window_closed():
    with _app_ctrl["lock"]:
        _app_ctrl["live"] = max(0, _app_ctrl["live"] - 1)


def live_window_count():
    with _app_ctrl["lock"]:
        return _app_ctrl["live"]


def request_focus_or_open():
    """이미 열린 창이 있으면 포커스 요청, 없으면 새 창 hook 실행 — 재실행/트레이/엔드포인트 공용.
    반환 action: focus(기존 창 앞으로) | open(새 창) | none(창 미관리 모드) | error."""
    if live_window_count() > 0:
        _app_ctrl["focus"].set()               # 창 루프가 폴링해 앞으로 가져온다
        return {"action": "focus"}
    hook = _app_ctrl["open_hook"]
    if not hook:
        return {"action": "none"}               # plain 모드 등 — 창을 관리하지 않는다
    try:
        hook()
        return {"action": "open"}
    except Exception:
        return {"action": "error"}


def consume_focus_request():
    """창 루프가 **자기 스레드에서** 호출 — 포커스 요청이 있었으면 True(그리고 소비)."""
    if _app_ctrl["focus"].is_set():
        _app_ctrl["focus"].clear()
        return True
    return False


@app.post("/api/app/open")
async def api_app_open():
    """다른 실행 인스턴스(런처)가 '창을 띄우거나 포커스' 요청 — 단일 인스턴스 동작의 진입점."""
    return request_focus_or_open()


# ── 업데이트 확인 (배포 repo 가 원격보다 뒤처졌나) ─────────────────────────
from app.infra.settings import APP_ROOT as _APP_ROOT        # noqa: E402
from app.infra.version import pinned_rev                    # noqa: E402
from app.infra.update_check import UpdateChecker            # noqa: E402

_updater = UpdateChecker(_APP_ROOT)
_updater.start()


def _start_auth_keepalive():
    """Jira 포함 활성 서비스의 인증을 유지한다 (prod 전용, 백그라운드).

    SSO 쿠키는 도메인별로 따로 만료된다 — Jira 는 멀쩡한데 Confluence 만 죽는 일이 흔하다.
    지금까지는 검색이 401 을 맞고 나서야 갱신을 시도했고, 그 갱신이 실패하면 스로틀 때문에
    한동안 재시도조차 안 해서 '검색을 켜면 Confluence 결과가 한참 안 나온다' 가 됐다.
    사람이 쓰기 전에 뒤에서 데워 두면 그 순간 자체가 사라진다.

    첫 확인은 조금 늦춘다 — 기동 직후엔 화면이 쓸 조회가 몰리는데, 거기에 인증 왕복을
    얹으면 첫 화면이 그만큼 늦어진다."""
    import threading

    def loop():
        import time as _t
        _t.sleep(20)                                   # 기동 직후는 양보
        while True:
            try:
                _client.keepalive_auth()
            except Exception:
                pass                                   # 유지 작업이 앱을 방해하면 안 된다
            _t.sleep(_client.KEEPALIVE_EVERY)

    threading.Thread(target=loop, name="auth-keepalive", daemon=True).start()


if _settings.jira_env == "prod":
    _start_auth_keepalive()


def api_update():
    """배포 repo 의 업데이트 가능 여부. {available, behind, current, ok, checkedAt}. 즉답(캐시)."""
    return _updater.get()


@app.get("/api/update")
async def api_update_route():
    return api_update()


def api_app_update_restart():
    """UI '업데이트' → 트레이의 '업데이트 후 재시작'을 실행(git pull + 재기동). 트레이 모드에서만."""
    return request_restart()


@app.post("/api/app/update-restart")
async def api_app_update_restart_route():
    return api_app_update_restart()


@app.get("/api/app/rev")
async def api_app_rev():
    """실행 중인 이 인스턴스의 코드 커밋(짧은 해시). 새 run.bat 이 '떠 있는 게 최신인가' 판정에 쓴다."""
    return {"rev": _BUILD_REV}


class _RevealBody(BaseModel):
    path: str


@app.post("/api/app/reveal")
def api_app_reveal(body: _RevealBody):
    """받은 파일을 **탐색기에서** 보여 준다(그 파일이 선택된 채로 폴더가 열린다).

    앱 창(Chromium)에는 다운로드 표시줄이 없어 저장 뒤 경로만 알림으로 띄웠는데, 경로를 읽고
    직접 탐색기를 여는 건 결국 사용자 몫이었다. 알림에서 바로 열게 한다.

    **'다운로드' 폴더 안의 파일만 연다.** 임의 경로를 열어 주는 창구가 되면, 로컬에 떠 있는
    이 서버로 아무 파일이나 지목하는 요청이 들어올 수 있다. 우리가 파일을 떨구는 곳은 거기
    하나뿐이라 이 제한으로 잃는 기능이 없다."""
    import subprocess
    from pathlib import Path
    try:
        p = Path(body.path).resolve()
        root = (Path.home() / "Downloads")
        root = (root if root.is_dir() else Path.home()).resolve()
        if not p.is_file() or root not in p.parents:
            raise HTTPException(status_code=400, detail="다운로드 폴더 안의 파일만 열 수 있습니다.")
        if sys.platform == "win32":
            # /select, 뒤에는 공백 없이 경로가 붙어야 한다(explorer 의 오래된 인자 규칙).
            subprocess.Popen(["explorer", f"/select,{p}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p.parent)])
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:200])


@app.get("/api/app/assets")
def api_app_assets():
    """프론트 정적 자원(js/css) 전체 목록 — **자가복구 새로고침**(index.html 의 감시자)이 쓴다.

    Chrome 의 일반 새로고침은 **본문서만 재검증하고 서브리소스는 캐시 규칙대로** 쓴다(2017 reload
    최적화). 그래서 옛 JS 가 캐시에 박히면 `location.reload()` 로는 안 풀리고 Ctrl+Shift+R 만 들었다.
    감시자는 이 목록을 `fetch(cache:"reload")` 로 한 번 훑어 **캐시 항목 자체를 새것으로 갈아끼운 뒤**
    새로고침한다 — 그게 강제 새로고침과 같은 효과다."""
    if not STATIC_DIR.exists():
        return {"assets": []}
    out = []
    for p in sorted(STATIC_DIR.rglob("*")):
        if p.is_file() and p.suffix.lower() in (".js", ".css"):
            out.append("/" + p.relative_to(STATIC_DIR).as_posix())
    return {"assets": out}


@app.post("/api/app/quit")
async def api_app_quit():
    """이 인스턴스를 **재시작 없이** 깨끗하게 종료 — 새 인스턴스(run.bat)가 이어받을 때.
    응답(200)을 먼저 보내고 잠시 뒤 종료하므로, 호출자는 200 을 받고 포트 해제를 기다리면 된다."""
    return request_quit()


@app.exception_handler(SessionExpired)
def _on_session_expired(request: Request, exc: SessionExpired):
    """세션 없음(LoginRequired)·만료(SessionExpired) → 500 대신 401 + needLogin 플래그.

    여기까지 왔다는 건 **캐시로도 못 막았다**는 뜻이다(캐시가 있으면 낡은 값으로 답했다).

    ★ 하지만 **개별 요청의 401 을 세션 만료로 단정하지 않는다.** XSRF 거절·특정 엔드포인트
      권한·상류 순간 오류도 401 로 온다. 그걸 만료로 처리하면 프론트가 로그인을 걸고
      인증 창이 뜬다(사용자가 겪은 '자꾸 크로미움 창 뜨는' 그것이다).
      /myself 로 한 번 확인해서 **세션이 정말 죽었을 때만** needLogin 을 켠다.
      살아 있으면 이 요청만 실패시킨다 — 화면은 그대로다.
    """
    if _settings.jira_env == "prod":
        try:
            session_state = _client.direct_session_state()
        except UpstreamBusy as busy:
            return _on_upstream_busy(request, busy)
        if session_state == "alive":
            return JSONResponse(
                status_code=502,
                content={"error": "요청이 거절되었습니다(세션은 정상) — " + str(exc)[:160]})
        if session_state == "unknown":
            # 두 번째 /myself까지 네트워크 때문에 판정하지 못한 상태다. 이를 '만료'로 찍으면
            # 로그인 창이 뜨고, 사용자는 세션이 자꾸 유실된다고 느낀다. 연결 장애로 남겨 둔다.
            _client.mark_upstream_down(str(exc)[:120])
            return JSONResponse(
                status_code=503,
                content={"error": "Jira 연결 상태를 확인하지 못했습니다. 잠시 후 자동 재시도합니다.",
                         "retryable": True, "needLogin": False})
    # 세션이 정말 죽었다 — 다음 호출들이 죽은 세션에 붙어 수십 초를 버리지 않게 표시하고,
    # **/api/status 도 이 사실을 알게 한다**(예전엔 세션 파일만 보고 '인증됨' 이라 답해,
    # 프론트 감시자가 거짓 auth-ok 를 쏘고 감시를 멈췄다 → 로그인해도 화면이 안 살아났다).
    _client.mark_session_dead(str(exc)[:120])
    return JSONResponse(
        status_code=401,
        content={"needLogin": True, "env": _settings.jira_env, "detail": str(exc)})


@app.exception_handler(PermissionDenied)
def _on_permission_denied(request: Request, exc: PermissionDenied):
    """An authenticated per-issue denial is not an SSO incident.

    The provider already proved Jira ``/myself`` while classifying this 403.  Returning a direct
    permission response keeps best-effort pages usable and avoids the old duplicate identity
    probe followed by a misleading 502 or login prompt.
    """
    return JSONResponse(
        status_code=403,
        content={"error": "이 Jira 항목을 볼 권한이 없습니다.",
                 "permissionDenied": True, "needLogin": False})


@app.exception_handler(UpstreamResponseTooLarge)
def _on_source_response_too_large(request: Request, exc: UpstreamResponseTooLarge):
    from app.auth.response_body import error_payload
    return JSONResponse(status_code=413, content=error_payload(exc))


@app.exception_handler(MutationOutcomeUnknown)
def _on_mutation_outcome_unknown(request: Request, exc: MutationOutcomeUnknown):
    """응답 유실 가능 쓰기는 입력 보존 + 동일 mutation id 재조사를 명시한다."""
    # 색인 반영 grace/모호한 대조 결과는 Jira transport 장애가 아니다. 실제 network/5xx에서만
    # 회로를 열어 unrelated 화면의 정상 요청까지 막지 않는다.
    if exc.upstream_failed:
        _client.mark_upstream_down(str(exc)[:160])
    return JSONResponse(
        status_code=503,
        content={
            "error": str(exc), "retryable": True, "uncertain": True,
            "clientMutationId": exc.mutation_id,
        },
    )


@app.exception_handler(UpstreamUnavailable)
def _on_upstream_unavailable(request: Request, exc: UpstreamUnavailable):
    """망/Playwright transport 장애는 인증 만료와 분리한다.

    여기서 ``session_alive()`` 를 다시 부르면 이미 굳은 큐를 한 번 더 기다리게 된다. 회로만
    잠깐 열어 캐시로 버티게 하고 503으로 즉시 돌려, localhost UI와 트레이는 계속 살린다.
    """
    if isinstance(exc, QueryStateChanged):
        return _on_query_state_changed(request, exc)
    if isinstance(exc, UpstreamBusy):
        return _on_upstream_busy(request, exc)
    _client.mark_upstream_down(str(exc)[:160])
    return JSONResponse(
        status_code=503,
        content={"error": "Jira 연결이 응답하지 않습니다. 앱은 계속 실행 중이며 잠시 후 자동 재시도합니다.",
                 "retryable": True, "detail": str(exc)[:200]})


@app.exception_handler(QueryStateChanged)
def _on_query_state_changed(request: Request, exc: QueryStateChanged):
    return JSONResponse(
        status_code=503, headers={"Retry-After": "1"},
        content={"error": str(exc), "code": "query_state_changed",
                 "retryable": True, "needLogin": False})


@app.exception_handler(RequestCancelled)
def _on_request_cancelled(request: Request, exc: RequestCancelled):
    return JSONResponse(status_code=499, content={"error": "요청이 취소되었습니다.",
        "code": "request_cancelled", "retryable": False, "needLogin": False})


@app.exception_handler(CacheReadPolicyError)
def _on_cache_policy_unavailable(request: Request, exc: CacheReadPolicyError):
    """A failed freshness proof is local to this read, without an authentication side effect."""
    return JSONResponse(
        status_code=503, headers={"Retry-After": "1"},
        content={"error": str(exc), "code": "cache_policy_unavailable",
                 "retryable": True, "needLogin": False})


@app.exception_handler(UpstreamBusy)
def _on_upstream_busy(request: Request, exc: UpstreamBusy):
    # Queue pressure is neither a lost session nor proof of an ambiguous write.
    # Do not claim an entire multi-step command was unexecuted here.
    return JSONResponse(
        status_code=503, headers={"Retry-After": "1"},
        content={"error": "Jira 요청이 많아 잠시 대기 중입니다. 잠시 후 다시 시도해 주세요.",
                 "code": "upstream_busy", "retryable": True, "needLogin": False})


def _build_rev():
    """실행 중인 코드의 버전(릴리즈 태그 우선) — 최신 배포본인지 눈으로 확인하기 위함.
    (배포·재시작을 깜빡해 옛 코드가 도는 경우가 잦다.)
    판정 로직은 run.py 와 **같은 함수**를 써야 한다 — version.code_rev 의 주석 참고."""
    from app.infra.version import code_rev
    return code_rev() or "(unknown)"


_BUILD_REV = _build_rev()


# ── 개발자용 진단(dev tools) — 지금은 전부 열림. 노출 제어는 나중에 역할 훅(devtools.enabled)으로 ──
from app.infra import devtools as _devtools   # noqa: E402


def _probe_result(label, fn, kind=None, full=False):
    """fn() 상류 호출 결과에서 **필요한 필드만**(값 마스킹) 추려 돌려준다.
    kind 가 있으면 digest(결과배열 위치 + 첫 항목 핵심 구조)만. full=1 이면 전체 스키마도."""
    try:
        raw = fn()
    except Exception as e:
        err = {"label": label, "rev": _BUILD_REV, "error": str(e)}
        st = getattr(e, "status", None)
        if st is not None:
            err["status"] = st
            err["body_preview"] = getattr(e, "body", "")
            if st == 403:
                err["hint"] = ("403 — XSRF 또는 권한. 헤더는 붙였으니, 앱을 최신으로 재시작했는지 확인. "
                               "그래도 403 이면 이 경로에 code search 권한이 없거나 엔드포인트가 다를 수 있음.")
        return err
    out = {"label": label, "rev": _BUILD_REV}
    if kind:
        out["digest"] = _devtools.bitbucket_digest(raw, kind)
    if full or not kind:
        out["schema"] = _devtools.schema_of(raw)
    return out


if _devtools.enabled(_settings, "bitbucket_probe"):
    # 사내 Bitbucket 실제 응답 형태를 확인(값 마스킹). code/repo 검색 mock 을 실물에 맞추기 위한 일회성.
    _BB = (_settings.bitbucket_base or "").rstrip("/")

    @app.get("/api/dev/bitbucket/repos")
    def _dev_bb_repos(name: str = "", limit: int = 3, full: bool = False):
        _require_manager()
        base = _BB
        return _probe_result(
            "GET /rest/api/1.0/repos",
            lambda: _client.provider.get_json(base + "/rest/api/1.0/repos",
                                              params={"name": name, "limit": limit}),
            kind="repo", full=full)

    @app.get("/api/dev/bitbucket/diag")
    def _dev_bb_diag():
        """XSRF 진단 — Bitbucket 도메인 쿠키 이름·전송 헤더. code search 403 원인 파악용."""
        _require_manager()
        prov = _client.provider
        if not hasattr(prov, "_diag_write"):
            return {"note": "이 provider(로컬 basic/mock)는 쿠키 진단 미지원 — prod SSO 에서만."}
        return {"rev": _BUILD_REV, "diag": prov._diag_write(_BB + "/rest/search/latest/search")}

    @app.get("/api/dev/bitbucket/code")
    def _dev_bb_code(q: str = "test", limit: int = 3, full: bool = False):
        _require_manager()
        base = _BB
        body = {"query": q, "entities": {"code": {"start": 0, "limit": limit}}}
        return _probe_result(
            "POST /rest/search/latest/search",
            lambda: _client.provider.post_json(base + "/rest/search/latest/search", body),
            kind="code", full=full)


if _devtools.enabled(_settings, "cache_admin"):
    @app.post("/api/dev/cache/clear")
    def _dev_cache_clear():
        """전체 캐시를 비운다 — 배포 뒤 출력 형태가 바뀌었는데 SWR 이 옛 결과를 계속 낼 때.
        (개별 티켓만 털려면 /api/ticket/{key}/refresh.)"""
        _require_manager()
        _cache.invalidate()          # prefix 없이 = 전부
        return {"ok": True, "cleared": "all"}


# 설정 메뉴(Dev Tools 화면)가 노출할 dev API 목록(경로 + 설명). 실제 라우트와 손으로 맞춘다.
#   param       — 프론트가 입력칸을 띄우고 {param} 자리에 넣어 호출한다.
#   body        — POST 로 보낼 기본 JSON(없으면 {}).
#   note/danger — 화면 경고 문구 / 붉은 카드.
# ★ 각 항목은 **그 기능을 켠 블록과 같은 게이트** 아래 둔다. 예전엔 이 목록과 /api/dev/tools 가
#   bitbucket_probe 블록 안에 있어서, 그 하나만 꺼도 Dev Tools 화면이 통째로 죽었다.
_DEV_ENDPOINTS = [
    {"path": "/api/dev/sso", "label": "SSO 인증 상태", "method": "GET"},
    {"path": "/api/ticket/{key}/refresh", "label": "티켓 캐시 새로고침 (children/siblings/…)",
     "method": "POST", "param": "key", "placeholder": "예: DL-1234"},
]
if _devtools.enabled(_settings, "cache_admin"):
    _DEV_ENDPOINTS.append(
        {"path": "/api/dev/cache/clear", "label": "전체 캐시 비우기 (배포 뒤 SWR 옛 결과 강제 제거)",
         "method": "POST", "danger": True})
if _devtools.enabled(_settings, "bitbucket_probe"):
    _DEV_ENDPOINTS += [
        {"path": "/api/dev/bitbucket/diag", "label": "Bitbucket XSRF 쿠키 진단", "method": "GET"},
        {"path": "/api/dev/bitbucket/repos?limit=3", "label": "Bitbucket 저장소 검색(구조)", "method": "GET"},
        {"path": "/api/dev/bitbucket/code?q=test", "label": "Bitbucket 코드 검색(구조)", "method": "GET"},
    ]
if _devtools.enabled(_settings, "pat_probe"):
    _DEV_ENDPOINTS += [
        {"path": "/api/dev/pat/{service}", "label": "PAT 사용 가능 확인 (목록 조회 — 아무것도 만들지 않음)",
         "method": "GET", "param": "service", "placeholder": "jira 또는 confluence"},
        {"path": "/api/dev/auth/capabilities/{service}",
         "label": "상류 인증 수단 조사 (PAT / OAuth 1.0a) — 서버앱 전환 갈림길",
         "method": "GET", "param": "service", "placeholder": "jira 또는 confluence"},
        {"path": "/api/dev/auth/bearer/{service}",
         "label": "Keycloak 토큰을 REST 가 받아 주는가 (쿠키 없이 Bearer 만)",
         "method": "POST", "param": "service", "placeholder": "jira 또는 confluence",
         "note": "먼저 아래 body 의 token 에 사내 Keycloak 액세스 토큰을 넣어야 합니다. 저장하지 않습니다.",
         "body": {"token": ""}},
        {"path": "/api/dev/pat/{service}", "label": "PAT 발급 시도 (1일짜리로 발급 후 즉시 회수)",
         "method": "POST", "param": "service", "placeholder": "jira 또는 confluence", "danger": True,
         "note": "토큰 값은 앞 6자만 보여 주고 저장하지 않습니다. 회수 실패 시 응답에 표시됩니다.",
         "body": {"name": "lake-task-manager-probe", "days": 1, "cleanup": True}},
    ]
# LLM 진단 — 에이전트가 설치돼 있을 때만(라우트 자체가 그때만 붙는다).
# ★ Dev Tools 목록에 올리는 이유: 403·404 가 났을 때 **어느 호출의 어느 모델 이름**인지
#   보여 주는 것이 유일한 실마리다. 설정 화면의 '연결 확인'은 되고/안 되고만 말한다.
# (이 목록은 파일 위쪽에서 만들어진다 — 에이전트 설치는 맨 아래에서 붙으므로 그 결과를
#  여기서 못 본다. import 가능 여부만 미리 본다. config 모듈 자체는 langchain 없이도 뜬다.)
try:
    from app.agent import config as _agent_cfg
    _agent_ok = bool(_agent_cfg.available()[0])
except Exception:
    _agent_ok = False
if _agent_ok:
    _DEV_ENDPOINTS.append(
        {"path": "/api/agent/diagnose", "method": "GET",
         "label": "LLM 연결 해부 (대상 URL · 모델 3종 · 각 호출의 원문 오류)",
         "note": "키는 끝 4자만 보입니다. 채팅·간단한 역할·임베딩을 각각 한 번씩 부릅니다."})
_DEV_ENDPOINTS.append({"path": "/api/dev/tools", "label": "dev tools 목록", "method": "GET"})


@app.get("/api/dev/tools")
def _dev_tools_list():
    _require_manager()
    return {"enabled": sorted(_settings.dev_tools),
            "available": _devtools.DEV_TOOLS,
            "endpoints": _DEV_ENDPOINTS,
            "bitbucket_base": (_settings.bitbucket_base or "").rstrip("/") or "(미설정)"}


def _probe_service(svc):
    """서비스 하나의 인증 상태 — provider 세션으로 실제 호출. {service, base, authenticated, configured, detail}."""
    from app.auth.sso_session import _extract_user
    name, base, paths = svc["name"], svc["base"], svc["paths"]
    if not svc.get("configured"):
        return {"service": name, "base": "", "authenticated": False,
                "configured": False, "detail": "미설정 (config 의 base 필요)"}
    ok, detail = False, ""
    for path in paths:
        try:
            body = _client.provider.get_json(base.rstrip("/") + path, quiet=True)
            who = _extract_user(body)             # 인증 필요 엔드포인트가 200 이면 인증됨
            ok, detail = True, (f"{path} → {who}" if who else f"{path} → 200(인증됨)")
            break
        except Exception as e:
            detail = f"{path}: {getattr(e, 'status', '')} {type(e).__name__} {str(e)[:80]}".strip()
    return {"service": name, "base": base, "authenticated": ok, "configured": True, "detail": detail}


if _devtools.enabled(_settings, "pat_probe"):
    # ── 개인 액세스 토큰(PAT) 확인 ────────────────────────────────────────────
    # 지금 운영 인증은 **SSO 세션 재사용**이라 만료가 짧고(수 시간~하루) 무인 자동화가 안 된다.
    # PAT 가 열려 있으면 `PatAuthProvider` 하나만 더해 무인으로 승격할 수 있는데(AGENTS.md §11),
    # 사내 인스턴스에서 그 메뉴가 열려 있는지 **확인이 안 된 상태**다. 여기서 직접 찔러 본다.
    #
    # Jira/Confluence DC 8.14+ 는 같은 경로를 쓴다(경로 후보는 아래 _PAT_PROBES).
    #   GET    → 내 토큰 목록(읽기만 — 부작용 없음)
    #   POST   → 발급  { name, expirationDuration(일) }
    #   DELETE → 회수  /{tokenId}

    def _pat_base(service):
        for svc in getattr(_settings, "services", []):
            if svc["name"].lower() == (service or "").lower():
                if not svc.get("configured"):
                    raise HTTPException(status_code=400, detail=f"{svc['name']} base 가 config 에 없습니다.")
                return svc["name"], svc["base"].rstrip("/")
        raise HTTPException(status_code=404, detail=f"'{service}' 서비스를 모릅니다.")

    # 확인용 후보 경로 — **한 번에 다 찔러 본다.** 한 경로만 보고 404 를 받으면 "PAT 가 없다" 와
    # "우리가 엉뚱한 데를 쳤다"(context path·세션 만료·구버전 별칭)를 구분할 수 없다.
    #   sanity  — 이 base·세션으로 REST 가 되긴 하는지(여기서 실패면 PAT 얘기를 할 단계가 아니다)
    #   rest    — PAT REST 자원. latest 가 정석이고 1.0 은 옛 별칭
    #   ui      — 사람이 쓰는 PAT 화면. REST 가 404 인데 이건 200 이면 기능은 있고 REST 만 막힌 것
    _PAT_PROBES = {
        "jira": {"sanity": "/rest/api/2/myself",
                 "rest": ["/rest/pat/latest/tokens", "/rest/pat/1.0/tokens"],
                 "ui": ["/secure/ViewPersonalAccessTokens.jspa"]},
        "confluence": {"sanity": "/rest/api/user/current",
                       "rest": ["/rest/pat/latest/tokens", "/rest/pat/1.0/tokens"],
                       "ui": ["/plugins/personalaccesstokens/usertokens.action"]},
    }

    def _pat_try(url):
        """한 경로의 결과를 **상태코드 + 응답이 무엇이었는지**로 돌려준다.
        Jira 의 'Oops, You've found a dead link' 는 **HTML 404** 라 자원이 아예 없다는 뜻이고,
        JSON 404/403 은 자원은 있는데 막혔다는 뜻이다 — 대응이 달라 반드시 갈라야 한다."""
        try:
            body = _client.provider.get_json(url, quiet=True)
        except Exception as e:
            raw = (getattr(e, "body", "") or "")
            head = raw.lstrip()[:200]
            html = head.startswith("<") or "<html" in head.lower()
            out = {"status": getattr(e, "status", None), "ok": False,
                   "body": "HTML(오류 페이지)" if html else head[:160]}
            if html and ("dead link" in raw.lower() or "oops" in raw.lower()):
                out["meaning"] = "자원 없음 — Jira/Confluence 의 404 안내 페이지가 왔습니다(REST 자원 미등록)."
            elif out["status"] in (401, 403):
                out["meaning"] = "인증·권한에서 막힘(세션 또는 관리자 정책)."
            return out
        return {"status": 200, "ok": True,
                "body": type(body).__name__ + (f"[{len(body)}]" if isinstance(body, list) else "")}

    @app.get("/api/dev/pat/{service}")
    def _dev_pat_check(service: str):
        """PAT 를 **쓸 수 있는가**를 여러 경로로 한 번에 본다 — 전부 GET 이라 아무것도 만들지 않는다.

        하나라도 200 이면 supported. 전부 404 인데 sanity 가 200 이면 세션·주소는 멀쩡하고
        **그 인스턴스에 PAT 자원이 없는 것**이다(관리자가 껐거나 기능이 안 깔림)."""
        _require_manager()
        name, base = _pat_base(service)
        spec = _PAT_PROBES.get(name.lower())
        if not spec:
            raise HTTPException(status_code=400, detail=f"{name} 은 PAT 확인 대상이 아닙니다(jira·confluence).")

        sanity = _pat_try(base + spec["sanity"])
        rest = {p: _pat_try(base + p) for p in spec["rest"]}
        ui = {p: _pat_try(base + p) for p in spec["ui"]}

        live = next((p for p, r in rest.items() if r["ok"]), None)
        out = {"service": name, "base": base,
               "supported": bool(live), "restPath": live,
               "sanity": sanity, "rest": rest, "ui": ui}

        if live:
            body = _client.provider.get_json(base + live, quiet=True)
            items = body if isinstance(body, list) else (body or {}).get("values") or []
            # 토큰 이름·만료만. 토큰 값은 발급 순간에만 존재하고 목록엔 애초에 안 나온다.
            out["count"] = len(items)
            out["tokens"] = [{"id": t.get("id"), "name": t.get("name"),
                              "expiringAt": t.get("expiringAt"), "lastAccess": t.get("lastAccess")}
                             for t in items[:20]]
            out["verdict"] = f"PAT REST 사용 가능 ({live}). 무인 자동화(PatAuthProvider) 로 승격할 수 있습니다."
        elif not sanity["ok"]:
            out["verdict"] = ("이 base·세션으로는 REST 자체가 안 됩니다 — PAT 이전에 로그인/주소부터 "
                              "확인하세요(SSO 인증 상태 카드).")
        elif any(r["ok"] for r in ui.values()):
            out["verdict"] = ("PAT **화면은 있는데 REST 는 막혀 있습니다.** 화면에서 손으로 발급받아 쓰는 건 "
                              "되지만, 앱이 REST 로 발급하지는 못합니다.")
        else:
            out["verdict"] = ("이 인스턴스에 PAT 가 열려 있지 않습니다(REST·화면 모두 없음). "
                              "관리자가 껐거나 기능이 설치돼 있지 않습니다 — 승격하려면 관리자 요청이 필요합니다.")
        return out

    # ── 상류 인증 수단 조사 (서버앱 전환의 갈림길) ────────────────────────────────────
    # PAT 가 꺼져 있는 것이 확인된 뒤, 남은 후보는 둘이다.
    #   ① OAuth 1.0a (Application Link) — **사용자별** 자격. Jira 권한이 그대로 보존된다.
    #   ② 서비스 계정(basic) — 단순하지만 **모든 사용자가 한 계정 권한**으로 보게 된다.
    # 그리고 검증해야 할 가설이 하나 더 있다: 사내 Keycloak 토큰을 Jira REST 가 받아 주는가.
    # 받아 준다면 서버앱 전환이 통째로 쉬워지고, 안 받아 주면 ①/② 로 간다.

    _OAUTH_PATHS = ["/rest/applinks/1.0/manifest",          # applinks 플러그인 생존 확인(비관리자 OK)
                    "/plugins/servlet/oauth/request-token", # OAuth 1.0a 서블릿 존재
                    "/plugins/servlet/oauth/authorize"]

    @app.get("/api/dev/auth/capabilities/{service}")
    def _dev_auth_caps(service: str):
        """이 인스턴스가 **어떤 상류 인증을 받아 주는가**. 전부 GET — 아무것도 만들지 않는다."""
        _require_manager()
        name, base = _pat_base(service)
        pat = {p: _pat_try(base + p) for p in (_PAT_PROBES.get(name.lower(), {}).get("rest") or [])}
        oauth = {p: _pat_try(base + p) for p in _OAUTH_PATHS}
        out = {"service": name, "base": base,
               "pat": pat, "oauth1a": oauth,
               "patUsable": any(r["ok"] for r in pat.values()),
               "oauth1aLikely": any(r["ok"] or r.get("status") in (400, 401, 405)
                                    for r in oauth.values())}
        # 405/400/401 도 신호다 — '자원은 있는데 이 방식으로 부르면 안 된다' 는 뜻이라
        # 서블릿이 살아 있다는 증거다. 404(HTML)만이 '없다' 이다.
        if out["patUsable"]:
            out["verdict"] = "PAT 가 열려 있습니다 — PatAuthProvider 로 바로 승격 가능."
        elif out["oauth1aLikely"]:
            out["verdict"] = ("OAuth 1.0a 흔적이 있습니다 — 관리자에게 Application Link(incoming) "
                              "생성을 요청하면 **사용자별 자격**으로 서버앱 전환이 가능합니다.")
        else:
            out["verdict"] = ("PAT·OAuth 1.0a 둘 다 안 보입니다 — 서비스 계정(basic) 말고는 길이 없고, "
                              "그건 Jira 권한이 평평해지므로 보안 승인 사안입니다.")
        return out

    class _BearerBody(BaseModel):
        token: str = ""

    @app.post("/api/dev/auth/bearer/{service}")
    def _dev_auth_bearer(service: str, body: _BearerBody):
        """**사내 Keycloak 토큰을 Jira/Confluence REST 가 받아 주는가** — 이 하나가 갈림길이다.

        ★ 쿠키 없이 **맨 요청**으로 보낸다. SSO 세션이 실린 provider 로 보내면 성공했을 때
          그게 토큰 덕인지 쿠키 덕인지 알 수 없어, 실험의 의미가 사라진다.
        ★ 토큰은 **저장하지도 로그에 남기지도 않는다.** 응답에도 앞 6자만 돌려준다."""
        _require_manager()
        name, base = _pat_base(service)
        tok = (body.token or "").strip()
        if not tok:
            raise HTTPException(status_code=400, detail="token 이 비어 있습니다.")
        probe = (_PAT_PROBES.get(name.lower(), {}).get("sanity")) or "/rest/api/2/myself"
        import requests
        out = {"service": name, "path": probe, "tokenPrefix": tok[:6] + "…",
               "note": "쿠키 없이 Authorization 헤더만으로 보냈습니다. 토큰은 저장하지 않습니다."}
        try:
            r = requests.get(base + probe, timeout=20, allow_redirects=False,
                             headers={"Authorization": "Bearer " + tok,
                                      "Accept": "application/json"})
            out["status"] = r.status_code
            ct = (r.headers.get("content-type") or "")
            out["contentType"] = ct.split(";")[0]
            who = ""
            if "json" in ct:
                try:
                    j = r.json()
                    who = j.get("name") or j.get("key") or j.get("username") or ""
                except Exception:
                    who = ""
            out["user"] = who
            # 로그인 페이지로 302 하면 '거절' 이다(200 이 아니어도 헷갈리지 않게 밝힌다).
            out["accepted"] = bool(r.status_code == 200 and who)
            out["verdict"] = ("받아 줍니다 — 이 토큰으로 사용자별 REST 호출이 됩니다(서버앱 전환의 최단 경로)."
                              if out["accepted"] else
                              "거절했습니다 — Jira DC 는 REST 에서 IdP 토큰을 받지 않는 게 보통입니다. "
                              "OAuth 1.0a 나 서비스 계정으로 가야 합니다.")
        except Exception as e:
            out["status"] = None
            out["verdict"] = "요청 자체가 실패했습니다: %s %s" % (type(e).__name__, str(e)[:160])
        return out

    class _PatBody(BaseModel):
        name: str = "lake-task-manager-probe"
        days: int = 1                 # 시험 발급은 짧게 — 오래 사는 토큰을 실수로 남기지 않는다
        cleanup: bool = True          # 발급 직후 회수(기본) — 확인이 목적이지 사용이 아니다

    @app.post("/api/dev/pat/{service}")
    def _dev_pat_issue(service: str, body: _PatBody):
        """실제로 **발급해 본다.** 기본은 발급 직후 회수(cleanup) — 확인이 목적이라 흔적을 안 남긴다.

        ★ 토큰 값은 **발급 응답에만 한 번** 나오고 다시는 못 본다. 그래서 저장하지 않고,
          돌려줄 때도 앞 6자만 보낸다 — 화면·로그·캐시 어디에도 온전한 토큰이 남으면 안 된다.
          정말 쓰려면 cleanup=false 로 발급한 뒤 Jira 화면에서 직접 받아 쓰는 게 맞다."""
        _require_manager()
        name, base = _pat_base(service)
        spec = _PAT_PROBES.get(name.lower())
        if not spec:
            raise HTTPException(status_code=400, detail=f"{name} 은 PAT 확인 대상이 아닙니다(jira·confluence).")

        # **먼저 어느 경로가 살아 있는지 본다.** 고정 경로로 바로 POST 하면 404 하나만 돌아와
        # '기능이 없는 것'과 '경로가 다른 것'을 구분할 수 없다(실제로 그렇게 헷갈렸다).
        path = next((p for p in spec["rest"] if _pat_try(base + p)["ok"]), None)
        if not path:
            probe = _dev_pat_check(service)
            return {"service": name, "issued": False, "status": 404,
                    "detail": "PAT REST 자원이 없어 발급을 시도하지 않았습니다.",
                    "verdict": probe.get("verdict"), "probe": probe}
        try:
            r = _client.provider.post_json(
                base + path,
                {"name": body.name, "expirationDuration": max(1, int(body.days))}) or {}
        except Exception as e:
            return {"service": name, "issued": False, "path": path,
                    "status": getattr(e, "status", None),
                    "detail": f"{type(e).__name__} {str(e)[:200]}"}

        tok, tid = r.get("rawToken") or "", r.get("id")
        out = {"service": name, "issued": True, "id": tid, "name": r.get("name"),
               "expiringAt": r.get("expiringAt"),
               "tokenPrefix": (tok[:6] + "…") if tok else "",
               "note": "토큰 값은 발급 시 한 번만 나옵니다. 여기서는 앞 6자만 보여 주고 저장하지 않습니다."}
        if body.cleanup and tid:
            try:
                _client.provider.delete(base + path + "/" + str(tid))
                out["cleaned"] = True
            except Exception as e:
                # 못 지웠으면 **반드시 알린다** — 모르는 채로 살아 있는 토큰이 남는다.
                out["cleaned"] = False
                out["cleanupError"] = f"{type(e).__name__} {str(e)[:120]}"
        return out


if _devtools.enabled(_settings, "sso_status"):
    @app.get("/api/dev/sso")
    def _dev_sso_status():
        """각 서비스 인증 상태(전체). 개별 실시간 표시는 /api/dev/sso/{service} 를 병렬 호출.

        ★ 매니저 게이트를 걸지 말 것 — 인증 상태·로그인은 역할과 무관하다(누구나 로그인해야
          한다). 걸면 첫 실행에서 고리가 닫힌다: 세션 없음 → 매니저 판정 불가 → 403 →
          설정창엔 '오류' 만 뜨고 무엇을 해야 하는지 알 수 없다."""
        return {"targets": [_probe_service(svc) for svc in getattr(_settings, "services", [])],
                "note": "authenticated=false 인 서비스는 그 도메인 SSO 로그인이 안 된 것."}

    @app.get("/api/dev/sso/{service}")
    def _dev_sso_one(service: str):
        """서비스 하나만 인증 확인 — 설정창이 서비스별로 병렬 호출해 각각 실시간 렌더한다.
        (위와 같은 이유로 매니저 게이트 없음.)"""
        for svc in getattr(_settings, "services", []):
            if svc["name"].lower() == service.lower():
                return _probe_service(svc)
        return JSONResponse({"error": "unknown service", "service": service}, status_code=404)


def _session_user():
    """세션 사용자. 못 읽으면 {} — current_user() 는 예외를 삼키고 {} 를 준다."""
    try:
        return _client.current_user() or {}
    except Exception:
        return {}


def _is_manager(me=None):
    """Legacy API compatibility: this installation has one local operator."""
    return True


def _require_manager():
    """Compatibility callback; local features do not require a Jira role."""


def _my_modules_or_all():
    return False, None


def _scoped_people():
    return load_people()


def _require_module_access(module):
    """Every configured module is available to the local operator."""


def _require_person_access(user):
    """Every configured person is available to the local operator."""


@app.get("/api/health/live", include_in_schema=False)
async def live_health():
    """Process watchdog: no worker pool, cache lock, disk, Jira, or login probe."""
    try:
        components = _runtime_health_hook() if _runtime_health_hook else True
        healthy = components.get("healthy", False) if isinstance(components, dict) else components
    except Exception:
        components = {"healthy": False, "reason": "health_hook_error"}
        healthy = False
    # Component health is strict, but a responsive process retains its identity
    # throughout local recovery. Only an explicit native-owner grace expiry can
    # recommend replacement; pressure, Jira and MCP cannot request it here.
    restart_recommended = (not healthy and isinstance(components, dict)
                           and components.get("restartRecommended") is True)
    degraded = not healthy
    if _local_mcp.started:
        try:
            mcp_health = _local_mcp.transport_host.health_snapshot()
        except Exception:
            mcp_health = {"state": "unknown", "reason": "health_snapshot_error"}
        if mcp_health.get("state") != "healthy":
            components = {**(components if isinstance(components, dict) else {}),
                          "healthy": False, "mcp": mcp_health}
            degraded = True
    resources = resource_pressure.snapshot()
    activity = {**_http_activity,
                "mcp": sum(getattr(getattr(_local_mcp, name, None), "active_count", 0)
                           for name in ("_work_lane", "_control_lane")),
                "sso": active_sso_executions()}
    return JSONResponse(status_code=200,
                        content={"status": "ok", "processAlive": True,
                                 "degraded": degraded or bool(resources.get("busy")),
                                 "restartRecommended": restart_recommended, "pid": os.getpid(),
                                 "instance": os.environ.get("LAKE_SUPERVISED_WORKER", ""),
                                 "resources": resources,
                                 "activeWork": activity,
                                 **({"components": components} if isinstance(components, dict) else {})})


@app.get("/api/health")
def health():
    # ★ health 는 프로세스/localhost 생존 확인이다. Jira·SSO 를 절대 타지 않는다.
    # 런처·브라우저 부팅·새로고침이 모두 이 경로를 쓰므로, 여기서 /myself 를 기다리면 상류 장애가
    # 곧 앱 전체 장애로 보인다. 실제 세션 실패는 데이터 요청과 비동기 /api/status 재확인이 판정한다.
    need = _client.needs_login()
    st = _client.upstream_state()
    return {"status": "ok", "env": _settings.jira_env, "projectKey": _settings.project_key,
            "executionScope": {"environment": _client.env,
                "jiraBase": (_settings.jira_base or "").rstrip("/"), "projectKey": _settings.project_key},
            "needLogin": need, "rev": _BUILD_REV,
            # 이 사본이 특정 버전에 **묶여 있으면** 화면이 그렇게 말해야 한다. 안 그러면
            # "왜 업데이트가 안 되냐" 를 아무도 설명할 수 없다(옛 배포가 남긴 SHA 핀이 그랬다).
            "pinned": pinned_rev(_APP_ROOT),
            # 앱 URL(localhost/browse/KEY)을 붙여넣었을 때 실 Jira 주소로 바꾸기 위해 프론트에 노출
            "jiraBase": (_settings.jira_base or "").rstrip("/"),
            # 인증이 안 돼도 캐시가 있으면 화면은 띄운다 — 프론트가 이걸 보고 판단한다.
            "hasCache": st["hasCache"], "lastSyncAt": st["lastSyncAt"],
            "devTools": sorted(_settings.dev_tools)}


_ONLINE_CACHE = {"at": 0.0, "ok": True, "refreshing": False}
_ONLINE_LOCK = threading.Lock()


def _probe_online(timeout=1.2):
    """Jira 호스트에 **TCP 로 닿기만** 하는지. 인증을 타지 않으므로 싸고 빠르다.

    '오프라인' 과 '온라인인데 미인증' 은 사용자가 할 일이 다르다 — 전자는 기다리는 것 말곤
    없고, 후자는 로그인을 끝내면 된다. 화면이 둘을 같은 말로 뭉뚱그리면 안 된다.
    결과는 몇 초 캐시한다(상단 알림이 주기적으로 물어보므로).
    """
    import socket
    import time as _t
    from urllib.parse import urlparse
    # DNS and TCP may stall even with a socket timeout. Status returns its last
    # snapshot; one daemon probe updates it without occupying a request worker.
    def check():
        ok = False
        try:
            u = urlparse(_settings.jira_base or "")
            host, port = u.hostname, (u.port or (443 if u.scheme == "https" else 80))
            if host:
                with socket.create_connection((host, port), timeout):
                    ok = True
        except Exception:
            pass
        finally:
            with _ONLINE_LOCK:
                _ONLINE_CACHE.update(at=_t.monotonic(), ok=ok, refreshing=False)
    with _ONLINE_LOCK:
        if not _ONLINE_CACHE["refreshing"] and _t.monotonic() - _ONLINE_CACHE["at"] >= 5:
            _ONLINE_CACHE["refreshing"] = True
            threading.Thread(target=check, name="network-status", daemon=True).start()
        return _ONLINE_CACHE["ok"]


def api_status():
    """화면 상단 알림용 경량 상태 — **Jira 를 타지 않는다**(그래야 자주 물어도 된다).
    오프라인/인증 중인지, 지금 보고 있는 데이터가 언제 기준인지."""
    # 죽은 것으로 표시된 세션은 여기서 **뒤에서** 한 번씩 되살아났는지 본다. 이 함수는
    # 기다리지 않는다(스레드로 던진다) — 이 엔드포인트는 즉답이 규칙이다.
    # 이게 있어야 런처 창·다른 인스턴스로 로그인한 경우에도 화면이 스스로 살아난다.
    _client.session_recheck_async()
    st = _client.upstream_state()
    st["workspaceRevision"] = _local_mcp.workspace_config.revision()
    st["ticketRevision"] = _client._jql_policy.ticket_revision()
    return JSONResponse(_status_flags(st))


def _status_flags(st):
    """Memory-only auth flags must not wait for cache/configuration metadata."""
    st["env"] = _settings.jira_env
    need_login = _client.needs_login()
    down = bool(st["down"])
    # mode — 화면 상단 알림이 이 하나로 갈린다.
    #   ok             정상
    #   offline        망이 안 닿는다 → 기다리는 수밖에 없다
    #   authenticating 망은 닿는데 세션이 없다 → 로그인이 진행 중이다
    if not need_login and not down:
        st["mode"] = "ok"
    else:
        online = _probe_online()
        if not online:
            st["mode"] = "offline"
        elif need_login:
            st["mode"] = "authenticating"
        else:
            st["mode"] = "degraded"       # 망은 닿지만 Jira/Playwright 응답이 멎음
    st["needLogin"] = need_login
    st["loginAttempt"] = _login_requests.status("jira")
    return st


_STATUS_SNAPSHOT = {"value": None, "at": 0.0, "running": False}
_STATUS_LOCK = threading.Lock()


@app.get("/api/status")
async def api_status_route():
    import json
    import time
    snapshot = _STATUS_SNAPSHOT

    def refresh_snapshot():
        try:
            response = api_status()
            value = json.loads(response.body) if isinstance(response, JSONResponse) else response
            with _STATUS_LOCK:
                snapshot.update(value=value, at=time.monotonic())
        except Exception:
            # A locked/unavailable metadata store must not take auth/lifecycle
            # controls down or create an unbounded replacement thread stream.
            with _STATUS_LOCK:
                snapshot["at"] = time.monotonic()
        finally:
            with _STATUS_LOCK:
                snapshot["running"] = False

    with _STATUS_LOCK:
        if not snapshot["running"] and time.monotonic() - snapshot["at"] >= 1:
            snapshot["running"] = True
            threading.Thread(target=refresh_snapshot, name="status-metadata", daemon=True).start()
    # Usually metadata completes immediately. On cold/locked storage, return the
    # prior snapshot after a small async budget, keeping the event loop available.
    with anyio.move_on_after(.05):
        while snapshot["value"] is None and snapshot["running"]:
            await anyio.sleep(.001)
    with _STATUS_LOCK:
        st = dict(snapshot["value"] or {})
    st["down"] = _client.upstream_down()
    st["reason"] = getattr(_client, "_upstream_reason", "")
    return JSONResponse(_status_flags(st))


_AUTH_PROBE_LIMITER = anyio.CapacityLimiter(2)


@app.post("/api/auth/probe")
async def api_auth_probe_route(recover: bool = False, request: Request = None):
    return await anyio.to_thread.run_sync(partial(api_auth_probe, recover, request), limiter=_AUTH_PROBE_LIMITER)


def api_auth_probe(recover: bool = False, request: Request = None):
    """사용자가 유휴 상태에서 돌아왔을 때 실행하는 비차단형 프론트 백그라운드 확인.

    mock/local 은 외부 SSO가 없으므로 즉시 no-op. prod 에서만 Jira ``/myself``를 직접
    확인하고, 만료가 확실할 때 먼저 headless silent SSO 갱신을 시도한다. 사람 입력이
    필요한 경우에만 ``needLogin``을 반환해 기존 LoginOverlay 흐름으로 넘긴다.
    """
    if recover:
        from app.local_mcp.security import local_request_error
        error = local_request_error(request.scope, _settings.app_port) if request else "Local request required"
        if error:
            return JSONResponse({"error": error}, status_code=403)
        return JSONResponse(_client.proactive_auth_probe(force=True, wait=True))
    return JSONResponse(_client.proactive_auth_probe())


class _PrefsBody(BaseModel):
    cachePolicy: CachePolicy | None = None
    bitbucketEnabled: bool | None = None
    quickOpenHotkey: str | None = None


def _prefs_payload():
    return {"cachePolicy": _settings.cache_policy.model_dump(),
            "policyRevision": _settings.policy_revision,
            "bitbucketEnabled": bool(_settings.bitbucket_enabled),
            "bitbucketConfigured": bool(_settings.bitbucket_base),
            "quickOpenHotkey": _settings.quick_open_hotkey,
            # 에이전트가 안 붙었으면 화면이 그 사실과 **이유**를 보여야 한다.
            # "버튼이 없다"만으로는 사용자가 설치가 빠진 건지 고장인지 알 수 없다.
            "agentEnabled": bool(globals().get("_AGENT_ON")),
            "agentReason": globals().get("_AGENT_WHY") or ""}


@app.get("/api/prefs")
def api_prefs_get():
    """사람이 화면에서 켜고 끄는 설정 — Bitbucket 연동 여부, 빠른 열기 단축키."""
    return JSONResponse(_prefs_payload())


@app.put("/api/prefs")
def api_prefs_put(body: _PrefsBody):
    if body.cachePolicy is not None:
        try:
            _settings.set_cache_policy(body.cachePolicy)
        except OSError:
            raise HTTPException(500, "캐시 설정을 저장하지 못했습니다. 기존 설정을 유지합니다.")
        _cache.configure(_settings.cache_policy, _settings.policy_revision)
    if body.bitbucketEnabled is not None:
        _settings.set_bitbucket_enabled(body.bitbucketEnabled)
    if body.quickOpenHotkey is not None:
        _settings.set_quick_open_hotkey(body.quickOpenHotkey)
        hook = _app_ctrl.get("hotkey_hook")          # run.py 가 있으면 즉시 재등록(데스크톱 앱)
        if hook:
            try:
                hook(_settings.quick_open_hotkey)
            except Exception:
                pass
    return JSONResponse(_prefs_payload())


def _login_target(service):
    service = str(service or "jira").lower()
    target = next((item for item in _settings.auth_targets if item[0].lower() == service), None)
    if service not in ("jira", "confluence", "bitbucket") or target is None:
        raise ValueError("설정된 인증 서비스를 선택해 주세요.")
    return service, target


def _login_in_background(service):
    """Fallback for browser-only/headless servers; a single worker owns the login browser."""
    if not _login_requests.claim(service):
        return
    attempt_id = _login_requests.status(service)["attemptId"]
    succeeded = False
    try:
        from app.auth.sso_session import login_wait
        service, (_name, base, paths) = _login_target(service)
        succeeded = login_wait(base, _client.sso_store(), service=service, timeout=300, paths=paths, interactive=True)
        if succeeded:
            _client.reset_provider()
    except Exception as error:
        from app.infra.runtime_diagnostics import record_failure
        record_failure("sso-login", error)  # Type/frames/resource counters only; no cookies or raw exception text.
    finally:
        _login_requests.complete(service, succeeded, attempt_id)


def _dispatch_login(service):
    if live_window_count() > 0 or _app_ctrl["open_hook"] is not None:
        action = request_focus_or_open().get("action")
        if action in ("focus", "open"):
            # A tray window can fail while opening. Only an unclaimed request may fall back;
            # a live browser thread that already owns it can never get a duplicate window.
            fallback = threading.Timer(20, _login_in_background, args=(service,))
            fallback.daemon = True
            fallback.start()
            return
    threading.Thread(target=_login_in_background, args=(service,),
                     name="sso-login-" + service, daemon=True).start()


def request_service_login(service="jira"):
    """UI, tray and MCP share one explicit login attempt per service; return immediately."""
    if _settings.jira_env != "prod":
        return {"ok": True, "pending": False, "started": False, "required": False}
    service, _target = _login_target(service)
    return {"ok": True, **_login_requests.request(service, _dispatch_login)}


def consume_login_request():
    return _login_requests.claim()


def login_request_status(service):
    return _login_requests.status(service)


def complete_login_request(service, succeeded, attempt_id=None):
    _login_requests.complete(service, succeeded, attempt_id)


def api_login():
    """Start or join the existing Jira login flow without waiting for human input."""
    return request_service_login("jira")


@app.post("/api/login")
async def api_login_route(service: Literal['jira', 'confluence', 'bitbucket'] = 'jira'):
    return request_service_login(service)


@app.get("/api/login")
async def api_login_status_route(service: Literal['jira', 'confluence', 'bitbucket'] = 'jira'):
    return login_request_status(service)


def _may_edit(key: str) -> bool:
    """Jira metadata and the upstream write decide ticket permissions."""
    return True


def _require_edit(key: str):
    """Legacy command callback; do not infer Jira permission from local roles."""


class _OpenBody(BaseModel):
    url: str = ""


@app.post("/api/open")
def api_open(body: _OpenBody):
    """URL 을 **기본 브라우저**로 연다.

    앱 창은 Playwright 가 띄운 Chromium 이라 window.open 으로 열면 그 자동화 창 안에 또 하나가
    뜬다 — 탭·즐겨찾기·확장이 없는 창이라 '새 창에서 열기' 의 목적(평소 쓰는 브라우저에서 보기)에
    맞지 않는다. 서버가 로컬에서 도니 OS 기본 브라우저를 직접 띄우는 게 맞다.

    ★ 아무 URL 이나 열지 않는다 — 앱 자신과 설정된 Jira/Confluence 만. 로컬 서버가 임의 URL 을
      여는 통로가 되면, 화면에 뜬 남의 링크 하나로 무엇이든 실행시킬 수 있게 된다.
    """
    url = (body.url or "").strip()
    allowed = [f"http://127.0.0.1:{_settings.app_port}", f"http://localhost:{_settings.app_port}"]
    for base in (_settings.jira_base, _settings.confluence_base):
        if base:
            allowed.append(base.rstrip("/"))
    if not any(url.startswith(a) for a in allowed):
        return JSONResponse({"ok": False, "error": "허용되지 않은 주소입니다."}, status_code=400)
    import webbrowser
    ok = webbrowser.open(url)
    return JSONResponse({"ok": bool(ok)})


def api_update_fields(key: str, body: _FieldsBody):
    return update_fields_response(_client, _settings, key, body)


@app.get("/api/me")
def api_me():
    """세션 사용자 — 본인 댓글(수정/삭제) 판정 + 매니저 여부 + 모듈(내 Task 필터용)."""
    me = dict(_session_user())
    me["known"] = bool(me.get("id") or me.get("name"))   # 세션을 읽었는가
    me["manager"] = _is_manager(me)
    # 모듈 목록 — Task 화면의 '모듈' 필터용. 캐시된 디렉토리에서(매 요청 config 안 읽음).
    try:
        from app.infra.settings import module_dir, modules_of
        _dir = module_dir()
        me["modules"] = modules_of(me.get("id") or me.get("name") or "")
        me["allModules"] = _dir["modules"]
        # 모듈 → 인력(사번) 매핑 — Task 화면이 **네트워크 없이** '이 티켓이 이 모듈 소속인가' 를
        # 판정(수정 후 퀵필터 이탈 즉시 반영)하는 데 쓴다. 팀 규모라 작다(디렉토리 캐시에서).
        me["moduleUsers"] = _dir.get("people") or {}
    except Exception:
        me["modules"] = []
        me["allModules"] = []
        me["moduleUsers"] = {}
    # jira.yml search 에 등록된 Jira 프로젝트 — Task 화면 Project 필터의 **기본 체크 대상**.
    # 여기 없는 프로젝트의 티켓은 기본 언체크(노이즈 감춤). 사용자가 콤보에서 켤 수 있다.
    me["searchProjects"] = list(getattr(_client.s, "search_jira_projects", []) or [])
    return JSONResponse(me)


app.include_router(build_resource_router(get_client=lambda: _client, cache=_cache, settings=_settings))
app.include_router(build_confluence_router(get_client=lambda: _client))
app.include_router(build_confluence_download_router(get_client=lambda: _client))
app.include_router(build_confluence_authoring_router(get_client=lambda: _client))
app.include_router(build_mytasks_router(get_client=lambda: _client))
app.include_router(build_tracking_router(get_client=lambda: _client))
app.include_router(build_ticket_router(get_client=lambda: _client))
from app.routes.runtime_diagnostics import build_runtime_diagnostics_router
app.include_router(build_ticket_command_router(
    get_client=lambda: _client,
    settings=_settings,
    may_edit=_may_edit,
    require_edit=_require_edit,
    session_user=_session_user,
))
app.include_router(build_dashboard_router(
    client=_client,
    cache=_cache,
    settings=_settings,
    scoped_people=_scoped_people,
    require_manager=_require_manager,
    require_module_access=_require_module_access,
    require_person_access=_require_person_access,
))


def _classify_mcp_error(exc):
    """Share authentication recovery/circuit state with the UI without an HTTP round trip."""
    import json
    if isinstance(exc, MutationOutcomeUnknown):
        response = _on_mutation_outcome_unknown(None, exc)
    elif isinstance(exc, UpstreamUnavailable):
        response = _on_upstream_unavailable(None, exc)
    else:
        response = _on_session_expired(None, exc)
    payload = json.loads(response.body)
    return {"code": "authentication_required" if payload.get("needLogin") else "upstream_unavailable",
            "status": response.status_code, **payload}


from app.infra.settings import CACHE_DIR
from app.local_mcp.runtime import LocalMcpRuntime
app.include_router(build_runtime_diagnostics_router(directory=CACHE_DIR / "logs" / "runtime", port=_settings.app_port))

_local_mcp = LocalMcpRuntime(
    get_client=lambda: _client, settings=_settings,
    secret_path=CACHE_DIR / "local_mcp_secret.json", require_edit=_require_edit,
    require_person_access=_require_person_access, classify_error=_classify_mcp_error,
    require_manager=_require_manager, require_module_access=_require_module_access,
    scoped_people=_scoped_people,
    request_login=request_service_login,
)
_local_mcp.install(app)
from app.infra.runtime_diagnostics import install_runtime_monitor
install_runtime_monitor(app, directory=CACHE_DIR / "logs" / "runtime", mcp_host=_local_mcp.transport_host,
                        components=lambda: _runtime_health_hook() if _runtime_health_hook else None, revision=_BUILD_REV)

if _devtools.enabled(_settings, "hierarchy_test"):
    from app.routes.dev_hierarchy_probe import build_hierarchy_probe_router
    app.include_router(build_hierarchy_probe_router(
        runtime=_local_mcp, require_manager=_require_manager,
        state_dir=CACHE_DIR / "dev-hierarchy-runs",
    ))


# 티켓 단독 페이지 — Jira 와 같은 /browse/{key} URL. SPA 진입점을 그대로 돌려주고
# 어떤 티켓인지는 프론트가 경로에서 읽는다(서버 렌더링 없음).
# 정적 마운트("/") 보다 **먼저** 선언해야 마운트에 먹히지 않는다.
@app.get("/browse/{key}")
def browse_ticket(key: str):
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="frontend not built")
    return FileResponse(str(index), headers={"Cache-Control": "no-cache"})


class _RevalidatedStatic(StaticFiles):
    """정적 파일에 `Cache-Control: no-cache` — 브라우저가 **매번 ETag 로 재검증**(안 바뀌면 304).

    Cache-Control 이 없으면 브라우저는 휴리스틱 캐시(Last-Modified 기반 추정 TTL)로 재검증 없이
    옛 JS/CSS 를 계속 써서, 배포(핀 이동) 후에도 강제 새로고침(Ctrl+Shift+R) 전까지 옛 UI 가 남았다.
    로컬 서버라 재검증(304) 비용은 무시 가능 — 업데이트 후 **첫 실행부터** 새 UI 가 뜬다."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


# ── AI 에이전트 (선택 설치) ────────────────────────────────────────────────
# 에이전트 의존이 import 될 때만 `/api/agent/*` 가 붙는다. 대시보드만 쓰는
# 사용자에게 langchain·faiss 200MB+ 를 강요하지 않는다(devtools 게이팅과 같은 방식).
# ★ 정적 마운트보다 **먼저** — 아래 mount("/") 가 모든 경로를 먹는다.
try:
    from app.agent.routes import install as _install_agent
    _AGENT_ON, _AGENT_WHY = _install_agent(app)
except Exception as _e:                    # import 자체가 깨져도 대시보드는 떠야 한다
    _AGENT_ON, _AGENT_WHY = False, f"에이전트를 불러오지 못했습니다: {str(_e)[:200]}"


# 정적 프론트 (마지막에 마운트 — /api 라우트가 우선)
if STATIC_DIR.exists():
    app.mount("/", _RevalidatedStatic(directory=str(STATIC_DIR), html=True), name="static")
