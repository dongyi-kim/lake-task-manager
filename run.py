"""
Lake Task Manager — 로컬 실행 런처.

용도:
  1) 로컬 개발:   python run.py --reload      (코드·설정·정적 자산 hot reload)
  2) 일반/운영:   python run.py               (uvicorn + 앱 창 자동 오픈, 창 닫으면 종료)
  3) prod SSO:    python run.py login         (사내 SSO 1회 로그인 후 세션 저장)

앱 창 모드(기본): uvicorn 을 백그라운드 스레드로 띄우고, Playwright Chromium 을 '앱 창'으로
열어 http://localhost:PORT 를 보여준다. **그 창을 닫으면 서버·프로세스·런처(run.bat)가 함께 종료**
→ 강제종료 불필요. (playwright 미설치 또는 LAKE_NO_WINDOW=1 이면 기본 브라우저+수동종료로 폴백)

설정은 exe(또는 repo) 옆 config/jira.yml, 매핑은 config/*.yaml.
"""

import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import uvicorn

from app.infra.process_identity import reexec_with_process_name
from app.infra.runtime_diagnostics import (record_failure as _record_runtime_failure,
                                           record_browser_recovery as _record_browser_recovery)
from app.infra.settings import APP_ROOT, get_settings
from app.launcher.hotkey import parse_hotkey as _parse_hotkey
from app.launcher.window_recovery import WindowSessionFailure
from app.launcher.runtime_health import (
    probe_tray_pump as _probe_tray_pump,
    window_phase as _window_phase,
    runtime_status as _runtime_status,
    update_tray_probe as _update_tray_probe,
)
from app.launcher.instance import (
    port_is_listening as _port_is_listening,
    signal_existing_instance as _signal_existing_instance,
    wait_port_free as _wait_port_free,
    prepare_restart as _prepare_restart,
)
from app.launcher.shortcuts import (
    autostart_enabled as _autostart_enabled,
    ensure_start_menu_shortcut as _ensure_start_menu_shortcut,
    launcher_bat as _launcher_bat,
    set_autostart as _set_autostart,
)


# 창을 열자마자(서버 준비 전에도) 즉시 보여줄 부팅 로더 — 외부 자원 없는 self-contained data URL.
# 이렇게 하면 --app 초기 프레임이 '흰 화면 + 타이틀 localhost/' 대신 우리 스피너+제목으로 뜬다.
# 서버가 실제 응답하면 진짜 앱(http://localhost:PORT)으로 goto 해서 교체한다.
_BOOT_HTML = """<!doctype html><html lang=ko><head><meta charset=utf-8><title>Lake Task Manager</title>
<style>html,body{margin:0;height:100%}
body{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;
background:#f9f9f7;color:#0b0b0b;font-family:system-ui,"Segoe UI","Malgun Gothic",sans-serif}
.s{width:34px;height:34px;border-radius:50%;border:3px solid #e1e0d9;border-top-color:#6d4fc0;
animation:r .8s linear infinite}@keyframes r{to{transform:rotate(360deg)}}
.t{font-weight:600;font-size:16px;letter-spacing:-.2px}.u{font-size:12.5px;color:#6b778c}
@media(prefers-color-scheme:dark){body{background:#0f0f0e;color:#f2f2f0}
.s{border-color:#333;border-top-color:#8f6fe0}.u{color:#9aa4b2}}</style></head>
<body><div class=s></div><div class=t>Lake Task Manager</div><div class=u>불러오는 중…</div></body></html>"""
_BOOT_DATA_URL = "data:text/html;charset=utf-8," + urllib.parse.quote(_BOOT_HTML)
_APP_WINDOW_LOCK = threading.Lock()
_WINDOW_ICONS = {}


def _sso_login(s):
    from app.auth.sso_session import login
    login(s.jira_base, s.jira_state_path)


def _serve_bg(s, wait=True):
    """uvicorn 을 백그라운드(데몬) 스레드로 기동. wait=True 면 **실제 HTTP 응답까지** 확인 후 반환.
    (server.started 는 소켓 accept 보다 살짝 이를 수 있어, 그대로 창을 열면 --app 초기 로드가
     connection-refused → 흰 화면 고착. 실 연결 확인으로 이 레이스를 제거한다.)
    wait=False 면 즉시 반환(창을 먼저 띄우고 창의 goto 재시도가 준비를 커버 — 트레이/윈도 공용)."""
    config = uvicorn.Config("app.main:app", host=s.app_host, port=s.app_port, log_level="warning", proxy_headers=False)
    server = uvicorn.Server(config)
    server._ltm_stopped = threading.Event()
    server._ltm_error = None

    def run():
        try:
            server.run()
        except BaseException as error:  # Uvicorn bind failure raises SystemExit on this thread.
            server._ltm_error = error
            _record_runtime_failure("server", error)
        finally:
            server._ltm_stopped.set()

    server._ltm_thread = threading.Thread(target=run, name="app-server", daemon=True)
    server._ltm_thread.start()
    if wait:
        _wait_server_ready(server, s)
    return server


def _check_server(server):
    if server is not None and server._ltm_stopped.is_set():
        raise RuntimeError("앱 서버가 종료되었습니다.") from server._ltm_error


def _wait_server_ready(server, s, timeout=30):
    deadline = time.monotonic() + timeout
    probe = f"http://127.0.0.1:{s.app_port}/api/health/live"
    while time.monotonic() < deadline:
        _check_server(server)
        if getattr(server, "started", False):
            try:
                with urllib.request.urlopen(probe, timeout=min(1, max(.01, deadline - time.monotonic()))) as response:
                    if response.status == 200:
                        return
            except Exception:
                pass
        server._ltm_stopped.wait(min(.1, max(0, deadline - time.monotonic())))
    _check_server(server)
    raise RuntimeError("앱 서버가 제한 시간 안에 시작되지 않았습니다.")


def _warm_session_bg(s):
    """[prod] 서버가 준비되면 **백그라운드로** SSO 세션을 미리 데운다 — 앱 창(Chromium) 기동과 **병렬**.

    인증 provider 는 첫 인증 요청 때 헤드리스 Chromium 을 띄우는데, 지금은 그게 SPA 의 첫 데이터
    조회 시점(창이 뜬 뒤)에야 시작돼 첫 화면이 그만큼 늦다. 부팅 직후 여기서 미리 띄워 두면
    창이 뜨자마자 데이터가 즉답한다(세션이 살아 있는 재시작에서 특히 효과). 실패는 무해 —
    세션이 없거나 죽었으면 기존 창 SSO 흐름이 그대로 처리한다."""
    if s.jira_env != "prod":
        return

    def run():
        probe = f"http://127.0.0.1:{s.app_port}/api/health"
        for _ in range(80):                     # 서버 준비 대기(~20s)
            try:
                if urllib.request.urlopen(probe, timeout=2).status == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        try:
            import app.main as appmain
            appmain._client.warm_session()      # provider(헤드리스 Chromium)+세션 미리 로드/검증
        except Exception:
            pass
    threading.Thread(target=run, name="sso-warm", daemon=True).start()


def _silent_sso(context, base, paths):
    """**창 없이** 인증을 시도한다 — 리다이렉트만으로 끝나는 경우를 위해서다.

    같은 IdP 로 이미 로그인돼 있으면 서비스 첫 페이지를 한 번 받는 것만으로 세션이 선다
    (앱→IdP→앱 리다이렉트 체인이 자동으로 끝난다). 그때까지 창을 띄우면, 사람이 할 일이
    하나도 없는데 브라우저가 떴다 사라지는 것을 보게 된다.
    사람이 직접 입력해야 하는 경우에만 창을 연다(아래 _login_one_service).
    """
    from app.auth.sso_session import service_probe
    try:
        # request 는 창이 아니라 컨텍스트의 네트워크 스택을 쓴다 — 쿠키는 공유되고 화면엔 안 뜬다.
        context.request.get(base, timeout=20000)
    except Exception:
        return False, "조용한 시도 실패"
    return service_probe(context, base, paths)


def _silent_renew_via_provider(appmain, base, paths):
    """headless provider 로 **창 없이** 세션 갱신을 시도한다 — 리다이렉트만으로 끝나면 창이 안 뜬다.

    _silent_sso 는 `context.request.get`(HTTP 30x 만) 이라 SSO 의 JS/meta 리다이렉트를 못 따라가
    자주 헛돈다. provider 는 headless 컨텍스트라 거기서 진짜 페이지를 열면 리다이렉트 체인을
    끝까지 태우면서도 화면엔 아무것도 안 뜬다. 성공하면 provider 가 갱신된 세션을 저장·보유하므로
    이후 REST 는 바로 정상 응답이 온다. 사람이 입력해야 하는 경우엔 False → 호출부가 창을 연다."""
    try:
        from app.auth.base import write_upstream
        client = appmain._client
        name = next((name for name, target, _paths in client.s.auth_targets
                     if target.rstrip("/") == base.rstrip("/")), None)
        with write_upstream():
            return bool(name and client._renew_service(name))
    except Exception:
        return False


def _headless_cert_login(p, appmain, name, base, paths, timeout=10):
    """**창 없이**(headless) cert 자동 인증을 시도한다 — 첫 로그인 포함(provider 없어도 됨).

    사내 SSO 가 로컬 클라이언트 인증서로 자동 처리되면, id/pw 창을 띄울 이유가 없다. 별도
    headless 브라우저를 앱 창과 같은 Playwright(p)로 띄워 서비스로 이동하고, 인증이 서면
    (service_probe 200) storage_state 를 저장한다. 시간 안에 안 되면(사람 입력 필요) False →
    호출부가 그제서야 보이는 창을 연다. 기존 세션이 있으면 쿠키를 실어 리다이렉트만으로도 끝난다."""
    from app.auth.sso_session import service_probe
    from app.auth.sso_navigation import login_state, observe_login_page
    browser = None
    try:
        browser = p.chromium.launch(headless=True)
        store = appmain._client.sso_store()
        state = store.merged() if store.any_exists() else None
        ctx = browser.new_context(storage_state=state) if state else browser.new_context()
        pg = ctx.new_page()
        observe_login_page(pg)
        pg.goto(base, wait_until="domcontentloaded")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if service_probe(ctx, base, paths)[0]:
                store.save(name.lower(), login_state(ctx))
                appmain._client.reset_provider()
                print(f"[login]   {name} 창 없이 인증됨(cert 자동)")
                return True
            pg.wait_for_timeout(1000)
        return False
    except Exception as e:
        print(f"[login]   {name} headless 로그인 시도 실패(창으로 폴백): {e}")
        return False
    finally:
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass


def _poke_auth_changed(page):
    """앱 페이지에 '인증 상태가 바뀌었다' 를 즉시 알린다 — 설정창·상단 알림이 다음 폴링(4초)을
    기다리지 않고 **바로** 다시 확인하게. (앱 창 모드에서만 page 가 우리 앱이라 의미가 있다.)"""
    try:
        page.evaluate("() => window.dispatchEvent(new CustomEvent('auth-ok'))")
    except Exception:
        pass


def _login_one_service(page, context, name, base, paths, per_timeout, appmain):
    """서비스 하나를 앱 창에서 열어 SSO 로그인시키고 인증될 때까지 기다린다 — (ok, 이유).

    같은 IdP 면 리다이렉트만으로 즉시 인증되고, 아니면 로그인 화면이 떠서 사용자가
    직접 로그인한다. per_timeout 안에 안 되면 실패로 본다.
    """
    from app.auth.sso_session import service_probe
    from app.auth.sso_navigation import observe_login_page
    _window_phase("login-navigation", 60)
    observe_login_page(page)
    try:
        # networkidle — SSO 리다이렉트 체인(앱→IdP→앱)이 끝날 때까지 기다린다.
        # domcontentloaded 는 중간 리다이렉트 페이지에서 일찍 끝나 판정이 헛돈다.
        page.goto(base, wait_until="domcontentloaded")
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass                                          # 아이들 안 돼도 아래 재시도 루프가 커버
    except Exception as e:
        _record_runtime_failure("sso-login-navigation", e)
        return False, f"페이지 열기 실패({e})"
    landed = ""
    try:
        landed = page.url
    except Exception:
        pass
    print(f"[login]   {name} 창 착지: {landed}")           # IdP 로그인 페이지인지 서비스 홈인지 구분용
    deadline = time.monotonic() + per_timeout
    last = "대기 시간 초과(사용자 로그인 대기)"
    while time.monotonic() < deadline and not page.is_closed():
        # Healthy interactive waiting keeps pumping; each probe still has a finite deadline.
        _window_phase("login-input", max(30, 10 * len(paths)))
        ok, why = service_probe(context, base, paths)
        if ok:
            return True, why
        last = why
        page.wait_for_timeout(1500)
    return False, last


def _do_login_in_window(s, page, context, appmain, per_timeout=300, only_primary=False, p=None,
                        service=None, interactive=False):
    """[prod] **별도 임시 창**을 열어 Jira → Confluence → Bitbucket(설정된 것만) SSO 로그인.

    앱 창(page)은 건드리지 않는다 — 로그인 전용 페이지(창)를 새로 열어 거기서 IdP 로그인하고,
    끝나면 그 창만 닫는다. 쿠키/헤더는 context 공유라 로그인 결과가 앱에 그대로 반영된다.
    (init 스크립트·_openExternal 도 context 레벨이라 새 페이지에 자동 적용된다.)

    각 서비스는 도메인이 달라 SSO 쿠키가 따로 필요하다(하나만 로그인하면 나머지는 401).
    셋 중 하나라도 인증이 안 되면 세션은 저장하되 로그인 미완료로 남긴다
    (앱은 '로그인 필요' 를 다시 띄운다 — 부분 인증이라도 되는 기능은 동작).
    interactive=True는 사용자가 누른 재인증이다. 이때는 긴 무음 확인보다 창을 먼저 연다.
    그 외 호출은 이미 인증된 서비스를 창 없이 통과시킨다.
    """
    from app.auth.sso_session import service_probe
    from app.auth.sso_navigation import login_state
    targets = getattr(s, "auth_targets", None) or [("Jira", s.jira_base.rstrip("/"), ["/rest/api/2/myself"])]
    if service:
        targets = [target for target in targets if target[0].lower() == service.lower()]
    elif only_primary:
        # ★ **앱을 켤 때는 Jira 만 인증한다.** 예전엔 Jira·Confluence·Bitbucket 을 차례로 돌았는데,
        #   서비스마다 창을 띄우고 최대 5분씩 기다리는 동안 로그인 창이 화면에 남고, 세션 저장은
        #   전부 끝난 뒤라 그 사이 앱의 인증 표시가 됐다 안 됐다 했다. 앱이 뜨자마자 필요한 것은
        #   Jira 하나뿐이다 — 나머지는 트레이의 [SSO 인증] 에서 필요할 때 한다.
        targets = targets[:1]
    login_page = None
    results = []
    all_ok = False
    try:
        for name, base, paths in targets:
            _window_phase("login-probe", max(30, 10 * len(paths)))
            # 이미 세션이 살아 있으면(직전 로그인·리다이렉트) 창을 열지 않고 통과
            ok, why = (False, "사용자가 재인증을 요청했습니다") if interactive else service_probe(context, base, paths)
            silent_ok = False
            if not ok and not interactive:
                # ① 먼저 **창 없이** — headless provider 로 리다이렉트 체인을 완주시킨다.
                #    IdP 세션이 살아 있으면 사용자는 창을 아예 못 본다(대부분의 '계속 뜨는' 창이 이 경우).
                _window_phase("login-renewal", 120)
                if _silent_renew_via_provider(appmain, base, paths):
                    ok = True
                    silent_ok = True                      # provider 가 이미 저장·보유 → 아래서 또 저장 안 함
                    print(f"[login]   {name} 창 없이 인증됨(리다이렉트)")
            if not ok and not interactive and p is not None:
                _window_phase("login-headless", 120)
                # ② 그래도 안 되면(첫 로그인 등) **창 없이 cert 자동 인증**을 시도한다.
                #    사내 인증이 로컬 인증서로 자동 처리되면 여기서 끝 — id/pw 창이 안 뜬다.
                if _headless_cert_login(p, appmain, name, base, paths):
                    ok = True
                    silent_ok = True
            if not ok:
                # ③ 사람이 직접 입력해야 하는 경우에만 보이는 창을 연다.
                _window_phase("login-page", 45)
                if login_page is None or login_page.is_closed():
                    login_page = context.new_page()      # 로그인 전용 임시 창 (앱 창과 별개)
                try:
                    login_page.bring_to_front()
                except Exception:
                    pass
                ok, why = _login_one_service(login_page, context, name, base, paths, per_timeout, appmain)
            results.append((name, ok))
            print(f"[login] {name}: {'OK' if ok else '실패'} — {why}")
            # 되는 대로 **바로** 저장·반영한다. 전부 끝난 뒤에 저장하면 그 사이 앱은 여전히
            # 미인증으로 보이고, 사용자는 '됐다는데 안 됐다' 를 겪는다.
            if ok:
                _window_phase("login-save", 60)
                if not silent_ok:
                    # 창 로그인으로 붙은 경우만 앱 창(headed) 세션을 저장·반영한다.
                    # (창 없이 갱신됐으면 provider 가 이미 자기 세션을 저장·보유하고 있다.)
                    try:
                        appmain._client.sso_store().save(name.lower(), login_state(context))
                        appmain._client.reset_provider()
                    except Exception as e:
                        _record_runtime_failure("sso-session-save", e)
                        print(f"[login]   세션 저장 실패: {e}")
                        results[-1] = (name, False)
                # 인증이 방금 섰다 → 설정창·상단 알림이 **바로** 다시 확인하게 앱 페이지를 깨운다.
                _poke_auth_changed(page)
                # 이 서비스 로그인 창은 여기서 닫는다 — 다음 서비스를 기다리는 동안 떠 있을 이유가 없다.
                try:
                    if login_page is not None and not login_page.is_closed():
                        login_page.close()
                        login_page = None
                except Exception:
                    pass
        # 저장·반영은 위에서 서비스마다 이미 했다.
        # ★ **앱 페이지를 새로고침하지 않는다.** 인증이 잠깐 끊겼다 붙을 때마다 새로고침하면
        #   보던 티켓 창·쓰던 글·스크롤이 전부 날아간다(사용자가 겪은 '홈으로 돌아가고 새로 뜨는'
        #   그것이다). 세션은 이미 provider 에 반영됐고, 화면의 인증 표시는 상단 알림이
        #   주기적으로 확인해 스스로 바뀐다.
        all_ok = bool(results) and all(ok for _, ok in results)
        print("[login] " + ("전체 완료 — " if all_ok else "일부 미완료 — ")
              + ", ".join(f"{n}={'O' if ok else 'X'}" for n, ok in results))
    except Exception as e:
        _record_runtime_failure("sso-login-window", e)
        print(f"[login] 오류: {e}")
    finally:
        # 임시 로그인 창 + SSO 과정에서 뜬 팝업까지 전부 닫는다(앱 창 page 만 남긴다).
        _window_phase("login-cleanup", 60)
        # (IdP 가 새 창을 띄우면 login_page.close() 만으론 안 닫혀 'Jira 창이 계속 떠 있음' 이 된다.)
        try:
            for pg in list(context.pages):
                if pg is not page and not pg.is_closed():
                    pg.close()
        except Exception:
            pass
    return all_ok


def _run_pending_login(s, page, context, appmain, p=None):
    """Consume a service request on the existing browser thread and always release its slot."""
    service = appmain.consume_login_request()
    if not service:
        return
    attempt_id = appmain.login_request_status(service)["attemptId"]
    succeeded = False
    try:
        succeeded = _do_login_in_window(s, page, context, appmain, p=p, service=service, interactive=True)
    finally:
        appmain.complete_login_request(service, succeeded, attempt_id)


# 앱 페이지(localhost)에서 클릭한 외부 링크(Jira 등)를 캡처해 시스템 기본 브라우저로 넘긴다.
# guard: location 이 localhost 일 때만 → SSO 로그인(페이지가 Jira 로 이동한 상태)의 팝업은 건드리지 않음.
_EXT_LINK_JS = r"""
document.addEventListener('click', function(e){
  try {
    var h = location.hostname;
    if (h !== 'localhost' && h !== '127.0.0.1') return;   // 우리 앱 페이지에서의 클릭만
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a) return;
    var href = a.href || '';
    if (!/^https?:/i.test(href)) return;
    // data-external = 같은 호스트라도 시스템 브라우저로 (예: 티켓 '새 창에서 열기' → /browse/KEY).
    // 이게 없으면 내부 링크라 앱 창(Chromium)에 새 창으로 떠 버린다.
    // ★ 이름을 풀어 쓴다 — 예전엔 data-ext 였는데, 파일 확장자(extension)를 같은 이름으로
    //   붙이는 순간 **첨부 링크가 전부 외부 열기로 가로채졌다**. 짧은 이름은 뜻이 둘로 읽힌다.
    if (a.host === location.host && !a.hasAttribute('data-external')) return;
    // 내려받기 링크는 가로채지 않는다 — 브라우저가 저장하게 두고, 저장 결과는 아래
    // _wire_downloads 가 '다운로드' 폴더로 옮겨 알린다.
    if (a.hasAttribute('download')) return;
    // 일반 브라우저(크롬 등)에서는 손대지 않는다 — 새 탭은 브라우저가 더 잘 연다.
    // _openExternal 바인딩이 있다는 건 곧 '여기는 앱 창' 이라는 뜻이다.
    if (!window._openExternal) return;
    e.preventDefault();
    // ★ 서버(/api/open)를 **먼저** 쓴다. expose_function 바인딩은 Playwright 가 이벤트를
    //   넘겨줄 때만 실행돼, 메인 루프가 펌프를 못 도는 순간(로그인 창 대기·다운로드 저장 중 등)
    //   클릭이 그대로 삼켜진다 — '눌러도 아무 반응 없음' 이 그것이다. 서버 경로는 평범한 HTTP 라
    //   그런 타이밍을 타지 않는다. 허용 목록 밖 주소(임의 웹 문서)는 400 이 오므로 바인딩으로 뒤로 뺀다.
    fetch('/api/open', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                         body: JSON.stringify({ url: href }) })
      .then(function (r) { return r.json(); })
      .then(function (j) { if (!j || !j.ok) throw new Error('not opened'); })
      .catch(function () { try { window._openExternal(href); } catch (_) {} });
  } catch (_) {}
}, true);
"""


def _sys_open(url):
    import webbrowser
    try:
        webbrowser.open(url)
    except Exception:
        pass


def _downloads_dir():
    """OS 의 '다운로드' 폴더. 없으면 홈. (레지스트리까지 뒤지지 않는다 — 기본 위치면 충분하다)"""
    import pathlib
    d = pathlib.Path.home() / "Downloads"
    return d if d.is_dir() else pathlib.Path.home()


def _wire_downloads(context):
    """앱 창의 다운로드를 받아 둘 큐를 만든다(저장은 _drain_downloads 가 메인 루프에서).

    **왜 앱 창에서만 파일이 이상하게 저장됐나** — 앱 창은 Playwright 가 띄운 Chromium 이고,
    Playwright 는 다운로드를 가로채 자기 임시 폴더에 **GUID 이름(확장자 없음)** 으로 떨궈 둔다.
    원래 이름(suggested_filename)은 이벤트에만 들어 있어서, 우리가 save_as 로 옮겨 줘야
    사용자 폴더에 제 이름으로 남는다. 안 옮기면 창을 닫을 때 그 임시 파일도 지워진다.
    (일반 Chrome 에는 이 가로채기가 없으니 그냥 잘 받아진다 — 그래서 증상이 앱 창에서만 났다.)

    ★ 저장(save_as)을 **이벤트 핸들러 안에서 하면 안 된다.** sync API 에서 핸들러는 드라이버
      스레드에서 불리는데, 거기서 다시 Playwright 호출을 하면 완료되지 않는다(실제로 이벤트는
      왔는데 파일이 안 옮겨졌다). 핸들러는 객체만 담고, 실제 저장은 메인 루프가 한다.
    """
    import queue
    q = queue.Queue()
    context.on("download", lambda dl: q.put(dl))
    return q


def _drain_downloads(context, q):
    """받아 둔 다운로드를 '다운로드' 폴더로 옮기고 결과를 화면에 알린다. 메인 루프에서 호출."""
    while True:
        try:
            dl = q.get_nowait()
        except Exception:
            return
        try:
            name = dl.suggested_filename or "download"
            dest = _downloads_dir() / name
            stem, dot, ext = name.rpartition(".")
            i = 2
            while dest.exists():                       # 조용히 덮어쓰면 아까 받은 파일이 사라진다
                dest = dest.with_name(f"{stem} ({i}).{ext}" if dot else f"{name} ({i})")
                i += 1
            _window_phase("download", 15 * 60)
            try:
                dl.save_as(str(dest))
                _notify_page(context, {"ok": True, "name": dest.name, "path": str(dest)})
            finally:
                _window_phase("running", 15)
        except Exception as e:                         # 실패도 알린다 — 조용한 실패가 제일 나쁘다
            _notify_page(context, {"ok": False, "error": str(e)[:200]})


def _notify_page(context, detail):
    import json
    for pg in list(context.pages):
        try:
            pg.evaluate("(d) => window.dispatchEvent(new CustomEvent('lake-download', {detail: d}))",
                        detail)
        except Exception:
            pass


def _wire_external_links(context, page):
    """외부 링크를 새 Chromium 창 대신 시스템 기본 브라우저로 열도록 바인딩+init 스크립트 설치."""
    try:
        context.expose_function("_openExternal", _sys_open)   # 현재 페이지에도 바인딩 적용됨
        context.add_init_script(_EXT_LINK_JS)                 # 이후 네비게이션(SSO 로그인 등)용
        # Called before initial navigation; the boot data page has no external links.
    except Exception:
        pass


def _hide_console_win():
    """[Windows] 이 프로세스의 콘솔 창을 숨긴다 — run.bat 더블클릭으로 뜬 콘솔을 앱이 뜬 뒤 치운다.
    '닫는' 게 아니라 숨기는 것(FreeConsole 아님)이라 로그 출력은 계속 유효하고, 프로세스가 끝나면
    숨은 콘솔도 함께 사라진다. 셋업/기동 중 에러는 그 전까지 콘솔에 보이고, 창이 실제로 뜬
    뒤에만 숨긴다(on_ready). best-effort. LAKE_KEEP_CONSOLE=1 이면 안 숨긴다(디버깅용)."""
    if not sys.platform.startswith("win"):
        return
    if os.getenv("LAKE_KEEP_CONSOLE") in ("1", "true", "True"):
        return
    try:
        import ctypes
        from ctypes import wintypes
        ctypes.windll.kernel32.GetConsoleWindow.restype = wintypes.HWND
        ctypes.windll.kernel32.GetConsoleWindow.argtypes = []
        ctypes.windll.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        ctypes.windll.user32.ShowWindow.restype = wintypes.BOOL
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)   # SW_HIDE
    except Exception:
        pass


def _show_console_win():
    """Restore the launcher console when automatic recovery has exhausted its attempts."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes
        get_console = ctypes.windll.kernel32.GetConsoleWindow
        get_console.argtypes, get_console.restype = [], wintypes.HWND
        show = ctypes.windll.user32.ShowWindow
        show.argtypes, show.restype = [wintypes.HWND, ctypes.c_int], wintypes.BOOL
        hwnd = get_console()
        if hwnd:
            show(hwnd, 5)  # SW_SHOW
    except Exception:
        pass


# ── 전역 단축키(Windows): Ctrl+Alt+Space → 앱 창을 **지금 보고 있는 모니터**로 불러온다 ──────────
#   '내가 창으로 가는' 게 아니라 '창이 나에게 오는' 동작이다. 포그라운드 창이 있는 모니터의 작업영역
#   중앙으로 앱 창을 옮겨 전면화·포커스한다(다른 모니터·최소화·닫힘 모두 커버). 핸들은 64비트라
#   ctypes restype/argtypes 를 지정해 잘림(truncation)을 막는다. LAKE_NO_HOTKEY=1 로 끌 수 있다.
#   (가상 데스크톱 간 이동은 범위 밖 — 모니터 기준. 대부분의 '다른 화면 보는 중'은 이걸로 해결된다.)
def _cfg_win(u, ctypes, wintypes):
    H, V, D = wintypes.HWND, ctypes.c_void_p, wintypes.DWORD
    for fn, res, args in [
        (u.GetForegroundWindow, H, []),
        (u.MonitorFromWindow, V, [H, D]),
        (u.MonitorFromPoint, V, [wintypes.POINT, D]),
        (u.GetMonitorInfoW, wintypes.BOOL, [V, V]),
        (u.GetWindowTextLengthW, ctypes.c_int, [H]),
        (u.GetWindowTextW, ctypes.c_int, [H, wintypes.LPWSTR, ctypes.c_int]),
        (u.GetClassNameW, ctypes.c_int, [H, wintypes.LPWSTR, ctypes.c_int]),
        (u.IsIconic, wintypes.BOOL, [H]),
        (u.ShowWindow, wintypes.BOOL, [H, ctypes.c_int]),
        (u.GetWindowRect, wintypes.BOOL, [H, V]),
        (u.SetWindowPos, wintypes.BOOL, [H, H, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]),
        (u.SetForegroundWindow, wintypes.BOOL, [H]),
        (u.BringWindowToTop, wintypes.BOOL, [H]),
        (u.GetWindowThreadProcessId, D, [H, V]),
        (u.AttachThreadInput, wintypes.BOOL, [D, D, wintypes.BOOL]),
        (u.RegisterHotKey, wintypes.BOOL, [H, ctypes.c_int, wintypes.UINT, wintypes.UINT]),
        (u.UnregisterHotKey, wintypes.BOOL, [H, ctypes.c_int]),
    ]:
        fn.restype = res
        fn.argtypes = args


def _monitor_of(hwnd):
    """hwnd(없으면 커서)가 있는 모니터의 (작업영역 (l,t,r,b), HMONITOR). 실패 시 (None, None)."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    _cfg_win(u, ctypes, wintypes)

    class RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                    ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]
    MDN = 2                                          # MONITOR_DEFAULTTONEAREST
    if hwnd:
        mon = u.MonitorFromWindow(hwnd, MDN)
    else:
        pt = wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        mon = u.MonitorFromPoint(pt, MDN)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not u.GetMonitorInfoW(mon, ctypes.byref(mi)):
        return None, None
    w = mi.rcWork
    return (w.left, w.top, w.right, w.bottom), mon


def _find_app_hwnd():
    """Chromium 앱 창(제목에 'Lake Task Manager', 클래스 Chrome_WidgetWin_*) HWND. 없으면 None."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    _cfg_win(u, ctypes, wintypes)
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lp):
        n = u.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if "Lake Task Manager" in buf.value:
                cls = ctypes.create_unicode_buffer(64)
                u.GetClassNameW(hwnd, cls, 64)
                if cls.value.startswith("Chrome_WidgetWin"):
                    found.append(hwnd)
        return True
    u.EnumWindows(_enum, 0)
    return found[0] if found else None


def _desktop_diag(hwnd, ref_hwnd):
    """[Windows·읽기전용 진단] 앱 창과 현재(내가 보는 창) 데스크톱을 두 방법으로 비교한다.
    반환 dict {on: IsWindowOnCurrentVirtualDesktop, win: 앱창 데스크톱GUID, cur: 현재 데스크톱GUID,
    same: win==cur}. 멀티데스크톱에서 어떤 판정이 맞는지 로그로 보고 정확히 고치기 위한 것. 이동은 안 한다.
    COM 미지원이면 None."""
    if not (hwnd and ref_hwnd):
        return None
    import ctypes
    from ctypes import POINTER, byref, wintypes
    try:
        ole = ctypes.windll.ole32

        class GUID(ctypes.Structure):
            _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                        ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

        def mk(d1, d2, d3, tail):
            g = GUID()
            g.d1, g.d2, g.d3 = d1, d2, d3
            for i, b in enumerate(tail):
                g.d4[i] = b
            return g
        CLSID = mk(0xAA509086, 0x5CA9, 0x4C25, (0x8F, 0x95, 0x58, 0x9D, 0x3C, 0x07, 0xB4, 0x8A))
        IID = mk(0xA5CD92FF, 0x29BE, 0x454C, (0x8D, 0x04, 0xD8, 0x28, 0x79, 0xFB, 0x3F, 0x1B))
        try:
            ole.CoInitialize(None)
        except Exception:
            pass
        p = ctypes.c_void_p()
        if ole.CoCreateInstance(byref(CLSID), None, 1, byref(IID), byref(p)) != 0 or not p.value:
            return None
        slot = ctypes.cast(ctypes.cast(p, POINTER(ctypes.c_void_p))[0], POINTER(ctypes.c_void_p))
        WF = ctypes.WINFUNCTYPE
        IsOnCur = WF(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, POINTER(wintypes.BOOL))(slot[3])
        GetId = WF(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, POINTER(GUID))(slot[4])
        MoveTo = WF(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, POINTER(GUID))(slot[5])
        Release = WF(ctypes.c_ulong, ctypes.c_void_p)(slot[2])

        def _gs(g):
            return "%08X-%04X-%04X-%s" % (g.d1, g.d2, g.d3, bytes(g.d4).hex().upper())
        try:
            info = {"on": None, "win": "", "cur": "", "same": None}
            b = wintypes.BOOL()
            if IsOnCur(p, hwnd, byref(b)) == 0:
                info["on"] = bool(b.value)
            gw, gc = GUID(), GUID()
            if GetId(p, hwnd, byref(gw)) == 0:
                info["win"] = _gs(gw)
            if GetId(p, ref_hwnd, byref(gc)) == 0:
                info["cur"] = _gs(gc)
            if info["win"] and info["cur"]:
                info["same"] = info["win"] == info["cur"]
            return info                              # ★ 읽기전용(이동 안 함) — 두 판정법을 함께 본다
        finally:
            try:
                Release(p)
            except Exception:
                pass
    except Exception:
        return None


def _move_window_to_current_desktop(hwnd):
    """[Windows] 앱 창(hwnd)을 **지금 보고 있는 가상 데스크톱**으로 옮긴다.
    내부 IVirtualDesktopManagerInternal::MoveViewToDesktop 을 쓴다 — 공용 MoveWindowToDesktop 은
    교차프로세스(Chromium 창)에 E_ACCESSDENIED 지만 이건 **동작한다**(라이브 검증: Win11 24H2/26100).
    이미 현재 데스크톱이면 no-op. 되면 True. 빌드별 IID·vtable 차이는 **다중 IID 후보 + GetCount 검증
    + 예외처리**로 방어 — 안 되면 False 를 돌려 호출부가 그냥 포커스(기존 동작)로 폴백한다.
    IUnknown/서비스 체인: ImmersiveShell(로컬서버) → IApplicationViewCollection.GetViewForHwnd →
    IVirtualDesktopManagerInternal.{GetCurrentDesktop, MoveViewToDesktop}."""
    if not hwnd or not sys.platform.startswith("win"):
        return False
    import ctypes
    from ctypes import POINTER, byref, wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                    ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

    def _g(s):
        a, b, c, d, e = s.split("-")
        g = GUID(); g.d1, g.d2, g.d3 = int(a, 16), int(b, 16), int(c, 16)
        for i, x in enumerate(bytes.fromhex(d + e)):
            g.d4[i] = x
        return g

    def _vc(ptr, idx, argtypes, *args):
        slot = ctypes.cast(ctypes.cast(ptr, POINTER(ctypes.c_void_p))[0], POINTER(ctypes.c_void_p))
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(slot[idx])(ptr, *args)

    def _rel(ptr):
        try:
            _vc(ptr, 2, [])                          # IUnknown::Release
        except Exception:
            pass
    dbg = ((lambda *a: print("[hotkey.move]", *a, file=sys.stderr, flush=True))
           if os.getenv("LAKE_HOTKEY_DEBUG") in ("1", "true", "True") else (lambda *a: None))
    ole = ctypes.windll.ole32
    try:
        ole.CoInitialize(None)
    except Exception:
        pass
    view = ctypes.c_void_p()
    vdmi = ctypes.c_void_p()
    sp = ctypes.c_void_p()
    try:
        # ImmersiveShell — 로컬 서버(CLSCTX_LOCAL_SERVER=4). IServiceProvider 로 하위 서비스를 얻는다.
        if ole.CoCreateInstance(byref(_g("C2F03A33-21F5-47FA-B4BB-156362A2F239")), None, 4,
                                byref(_g("6D5140C1-7436-11CE-8034-00AA006009FA")), byref(sp)) != 0 or not sp.value:
            dbg("ImmersiveShell(CoCreateInstance) 실패")
            return False
        # IApplicationViewCollection → GetViewForHwnd(idx6) → 이 창의 IApplicationView.
        # IID 는 빌드마다 다를 수 있어 후보를 순회한다(GetViewForHwnd 성공이 곧 검증).
        for avc in ("1841C6D7-4F9D-42C0-AF41-8747538F10E5",     # Win10 1809+ / Win11
                    "2C08ADF0-A386-4B35-9250-0FE183476FCC"):    # 일부 Win10 빌드
            vcp = ctypes.c_void_p()
            if _vc(sp, 3, [POINTER(GUID), POINTER(GUID), POINTER(ctypes.c_void_p)],
                   byref(_g(avc)), byref(_g(avc)), byref(vcp)) == 0 and vcp.value:
                got = _vc(vcp, 6, [wintypes.HWND, POINTER(ctypes.c_void_p)], hwnd, byref(view)) == 0
                _rel(vcp)
                if got and view.value:
                    dbg("AVC ok (IID " + avc + ")")
                    break
        if not view.value:
            dbg("AVC/GetViewForHwnd 실패 — 이 빌드의 IApplicationViewCollection IID 불일치 가능")
            return False
        # IVirtualDesktopManagerInternal — 후보 IID 중 GetCount(idx3)가 1~64 로 정상인 것을 채택(vtable 검증).
        # idx 3(GetCount)/4(MoveViewToDesktop)/6(GetCurrentDesktop)는 Win10~Win11 24H2 에서 공통.
        for vd in ("4970BA3D-FD4E-4647-BEA3-D89076EF4B9C",       # Win11 24H2 (26100)
                   "53F5CA0B-158F-4124-900C-057158060B27",       # Win11 22H2/23H2 (22621/22631)
                   "A3175F2D-239C-4BD2-8AA0-EEBA8B0B138E",        # Win11 21H2 (22000)
                   "B2F925B9-5A0F-4D2E-9F4D-2B1507593C10",
                   "F31574D6-B682-4CDC-BD56-1827860ABEC6",        # Win10 1607~21H2
                   "094AFE11-44F2-4BA0-976F-29A97E263EE0"):
            v = ctypes.c_void_p()
            if _vc(sp, 3, [POINTER(GUID), POINTER(GUID), POINTER(ctypes.c_void_p)],
                   byref(_g("C5E0CDCA-7B6E-41B2-9FC4-D93975CC467B")), byref(_g(vd)), byref(v)) != 0 or not v.value:
                continue
            cnt = ctypes.c_uint(0)
            if _vc(v, 3, [POINTER(ctypes.c_uint)], byref(cnt)) == 0 and 1 <= cnt.value <= 64:
                dbg("VDMI ok (IID " + vd + ", desktops=" + str(cnt.value) + ")")
                vdmi = v
                break
            _rel(v)
        if not vdmi.value:
            dbg("VDMI 후보 모두 실패 — 이 빌드의 IVirtualDesktopManagerInternal IID 불일치")
            return False
        cur = ctypes.c_void_p()
        if _vc(vdmi, 6, [POINTER(ctypes.c_void_p)], byref(cur)) != 0 or not cur.value:   # GetCurrentDesktop
            dbg("GetCurrentDesktop 실패")
            return False
        hr = _vc(vdmi, 4, [ctypes.c_void_p, ctypes.c_void_p], view, cur)                 # MoveViewToDesktop
        _rel(cur)
        dbg("MoveViewToDesktop hr=" + hex(hr & 0xffffffff))
        return hr == 0
    except Exception:
        return False
    finally:
        for ptr in (view, vdmi, sp):
            if ptr.value:
                _rel(ptr)


def _place_window_on(hwnd, ref_fg, work, target_mon):
    """앱 창을 지금 보는 **데스크톱/모니터**로 데려와 전면화·포커스.
      1) 가상 데스크톱: 다른 데스크톱이면 **현재 데스크톱으로 옮긴다**(데스크톱을 바꾸지 않는다).
      2) 모니터: **다른 모니터에 있을 때만** 현재 모니터로 옮긴다(같은 화면이면 안 건드림 = 불필요한 이동 방지).
      3) 복구 + 전면화 + 포커스."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    _cfg_win(u, ctypes, wintypes)

    class RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]
    # 데스크톱 처리는 호출부(_summon_to_current)가 이미 끝냈다 — 여기선 모니터+포커스만.
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)                        # SW_RESTORE
    cur_mon = u.MonitorFromWindow(hwnd, 2)           # MONITOR_DEFAULTTONEAREST
    if work and target_mon and cur_mon != target_mon:
        # 다른 모니터에 있을 때만 옮긴다 — 크기는 유지(SWP_NOSIZE)하고 위치만 현재 모니터 중앙으로.
        r = RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        ww, wh = work[2] - work[0], work[3] - work[1]
        x = work[0] + max(0, (ww - w) // 2)
        y = work[1] + max(0, (wh - h) // 2)
        u.SetWindowPos(hwnd, 0, x, y, 0, 0, 0x0001 | 0x0040)   # SWP_NOSIZE | SWP_SHOWWINDOW
    # SetForegroundWindow 는 우리가 포그라운드 스레드가 아니면 무시된다 → 입력 스레드를 잠깐 붙인다.
    fg_tid = u.GetWindowThreadProcessId(ref_fg, None) if ref_fg else 0
    cur_tid = k.GetCurrentThreadId()
    attached = bool(fg_tid and fg_tid != cur_tid and u.AttachThreadInput(fg_tid, cur_tid, True))
    try:
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    finally:
        if attached:
            u.AttachThreadInput(fg_tid, cur_tid, False)


def _open_on_current(open_hook, fg, work, mon):
    """(기존 창이 있으면 닫힌 뒤) 새 창을 연다 — 새 창은 **현재 데스크톱**에 뜬다(데스크톱 안 바뀜).
    뜨면 현재 모니터로 데려와 포커스."""
    def go():
        for _ in range(40):                          # 기존 창이 닫힐 때까지 ~4s
            if _find_app_hwnd() is None:
                break
            time.sleep(0.1)
        try:
            if open_hook:
                open_hook()                          # 창 없음 → 새 창(현재 데스크톱)
        except Exception:
            pass
        for _ in range(60):                          # 새 창 대기 ~6s
            time.sleep(0.1)
            h = _find_app_hwnd()
            if h:
                _place_window_on(h, fg, work, mon)   # 이미 현재 데스크톱 → 모니터+포커스만
                return
    threading.Thread(target=go, name="hotkey-open", daemon=True).start()


def _summon_to_current(open_hook):
    """단축키 동작 — 앱 창을 **지금 보고 있는 가상 데스크톱/모니터**로 데려와 포커스한다.
    다른 데스크톱에 있으면 내부 API(MoveViewToDesktop)로 **창을 현재 데스크톱으로 옮긴다** — 사용자를
    다른 데스크톱으로 보내지 않는다(재오픈·깜빡임 없음). 그 API 가 안 되는 빌드면 폴백으로 그냥 포커스
    (그땐 Windows 가 전환). 그다음 다른 모니터면 현재 모니터로 옮기고 전면화. LAKE_HOTKEY_DEBUG=1 로그."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    _cfg_win(u, ctypes, wintypes)                    # ★ restype 지정 뒤에 handle 을 읽어야 잘림이 없다
    fg = u.GetForegroundWindow()                     # 포커스 뺏기 전 '내가 보는 창'
    work, mon = _monitor_of(fg)
    hwnd = _find_app_hwnd()
    if hwnd:
        moved = _move_window_to_current_desktop(hwnd)   # 다른 데스크톱이면 현재로 옮긴다(교차프로세스 OK)
        if os.getenv("LAKE_HOTKEY_DEBUG") in ("1", "true", "True"):
            print("[hotkey] hwnd=%s fg=%s moved=%s diag=%s" % (hwnd, fg, moved, _desktop_diag(hwnd, fg)),
                  file=sys.stderr, flush=True)
        _place_window_on(hwnd, fg, work, mon)        # 다른 모니터면 현재 모니터로 + 전면화 + 포커스
        return
    _open_on_current(open_hook, fg, work, mon)       # 창이 아예 없을 때만 새로 연다


# 핫키 스레드 상태 — set_hotkey_live 가 여기에 새 조합을 넣고 스레드를 깨워 재등록시킨다.
_HK = {"tid": 0, "want": None}
_HK_WM_APP = 0x8000     # 스레드에 '재등록' 을 알리는 사용자 메시지


def _hotkey_spec():
    """등록할 조합 — LAKE_HOTKEY(테스트용 override) > 저장된 설정 > 기본값."""
    spec = os.getenv("LAKE_HOTKEY")
    if spec:
        return spec
    try:
        return get_settings().quick_open_hotkey or "ctrl+alt+space"
    except Exception:
        return "ctrl+alt+space"


def set_hotkey_live(spec):
    """[설정/트레이] 단축키가 바뀌면 — 핫키 스레드에 재등록을 요청한다(즉시 반영, 재시작 불필요)."""
    if not sys.platform.startswith("win"):
        return
    _HK["want"] = spec
    tid = _HK["tid"]
    if tid:
        try:
            ctypes.windll.user32.PostThreadMessageW(tid, _HK_WM_APP, 0, 0)
        except Exception:
            pass


def _register_global_hotkey(on_fire):
    """[Windows] 전역 단축키(설정값, 기본 Ctrl+Alt+Space) — 누르면 on_fire(). 전용 스레드 루프.
    설정에서 조합을 바꾸면 set_hotkey_live 가 이 스레드를 깨워 **재등록**한다(재시작 불필요)."""
    if not sys.platform.startswith("win"):
        return
    if os.getenv("LAKE_NO_HOTKEY") in ("1", "true", "True"):
        return

    def run():
        import ctypes as _c
        from ctypes import wintypes
        u = _c.windll.user32
        _cfg_win(u, _c, wintypes)
        MOD_NOREPEAT, WM_HOTKEY, HID = 0x4000, 0x0312, 1
        _HK["tid"] = _c.windll.kernel32.GetCurrentThreadId()

        def _reg(spec):
            parsed = _parse_hotkey(spec) or _parse_hotkey("ctrl+alt+space")
            mods, vk, label = parsed
            u.UnregisterHotKey(None, HID)                # 이전 것 해제(첫 등록 땐 no-op)
            if u.RegisterHotKey(None, HID, mods | MOD_NOREPEAT, vk):
                print(f"[hotkey] {label} — 앱 창을 현재 데스크톱으로 호출")
                return True
            print(f"[hotkey] {label} 등록 실패(다른 앱이 선점했을 수 있음 — 설정에서 조합 변경 가능)", file=sys.stderr)
            return False
        _reg(_hotkey_spec())
        msg = wintypes.MSG()
        try:
            while u.GetMessageW(_c.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    try:
                        on_fire()
                    except Exception as e:
                        print(f"[hotkey] 처리 오류: {e}", file=sys.stderr)
                elif msg.message == _HK_WM_APP and _HK["want"]:
                    _reg(_HK["want"])                    # 설정에서 바뀐 조합으로 재등록
                    _HK["want"] = None
        finally:
            u.UnregisterHotKey(None, HID)
    threading.Thread(target=run, name="global-hotkey", daemon=True).start()


def _set_window_icon_win(ico_path):
    """[Windows] 앱 창(제목에 'Lake Task Manager' 포함)의 아이콘을 우리 .ico 로 직접 지정.
    Chromium --app 의 favicon 래스터화(작업표시줄 저화질)보다 확실. best-effort."""
    import sys
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        WM_SETICON, ICON_SMALL, ICON_BIG = 0x0080, 0, 1
        IMAGE_ICON, LR_LOADFROMFILE = 1, 0x0010
        found = []

        for fn, result_type, arguments in (
            (user32.GetWindowTextLengthW, ctypes.c_int, [wintypes.HWND]),
            (user32.GetWindowTextW, ctypes.c_int, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]),
            (user32.IsWindowVisible, wintypes.BOOL, [wintypes.HWND]),
            (user32.LoadImageW, wintypes.HANDLE,
             [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]),
        ):
            fn.restype, fn.argtypes = result_type, arguments

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum(hwnd, _lp):
            n = user32.GetWindowTextLengthW(hwnd)
            if n and user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if "Lake Task Manager" in buf.value:
                    found.append(hwnd)
            return True

        user32.EnumWindows.argtypes = [type(_enum), wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.EnumWindows(_enum, 0)
        if not found:
            return False
        def load_icon(size):
            key = (str(ico_path), size)
            if key not in _WINDOW_ICONS:
                handle = user32.LoadImageW(None, ico_path, IMAGE_ICON, size, size, LR_LOADFROMFILE)
                if handle:
                    _WINDOW_ICONS[key] = handle  # Windows retains these handles; keep two until process exit.
                return handle
            return _WINDOW_ICONS[key]

        big, small = load_icon(48), load_icon(16)
        send = user32.SendMessageTimeoutW
        send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                         wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        send.restype = ctypes.c_ssize_t
        result = ctypes.c_size_t()
        for hwnd in found:
            if big:
                send(hwnd, WM_SETICON, ICON_BIG, big, 0x0002, 200, ctypes.byref(result))
            if small:
                send(hwnd, WM_SETICON, ICON_SMALL, small, 0x0002, 200, ctypes.byref(result))
        return True
    except Exception:
        return False


def _appwin_profile():
    """앱 창 Chromium 프로필 경로 — SSO 세션 파일 옆에 둔다(같이 백업/삭제되게).
    고정 경로라 쿠키·로그인 상태가 창을 닫았다 열어도 남는다."""
    from pathlib import Path

    from app.infra.settings import get_settings
    try:
        base = Path(get_settings().jira_state_path).resolve().parent
    except Exception:
        base = Path.cwd()
    d = base / ".appwin-profile"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def _navigate_app(page, url, server=None, timeout=30):
    """Keep the entire initial navigation within one deadline, including DOM readiness."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _check_server(server)
        if page.is_closed():
            return False
        try:
            remaining = max(1, min(2000, int((deadline - time.monotonic()) * 1000)))
            page.goto(url, wait_until="domcontentloaded", timeout=remaining)
            remaining = max(1, min(2000, int((deadline - time.monotonic()) * 1000)))
            page.wait_for_selector(".app-boot, .wrap", state="attached", timeout=remaining)
            return True
        except Exception:
            _check_server(server)
            if page.is_closed():
                return False
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    raise RuntimeError("앱 화면을 제한 시간 안에 불러오지 못했습니다.")


def _window_session(s, auto_login=False, headless=False, on_ready=None, server=None):
    """앱 창(Playwright Chromium, --app 모드) 하나를 열고 **닫힐 때까지** 대기.
    서버는 이미 떠 있다고 가정(창의 goto 재시도가 준비를 커버) — 여기선 서버를 시작/종료하지 않는다.
    → 트레이가 이 함수를 스레드로 재사용한다. 프로필 소유자는 정리가 끝날 때까지 하나뿐이다.

    auto_login: 최초 오픈에서만 True — prod Jira 자동 취득 신호. (재오픈 땐 조용히 연다)
    on_ready:   창이 실제로 화면에 뜬 시점에 한 번 호출(트레이의 중복 클릭 가드 해제용).
    """
    url = f"http://127.0.0.1:{s.app_port}/"            # localhost 는 Windows 에서 ::1 폴백 지연
    import app.main as appmain
    from playwright.sync_api import TimeoutError as PWTimeoutError
    from playwright.sync_api import sync_playwright
    from app.launcher.window_recovery import BrowserOwnerProbe
    if not _APP_WINDOW_LOCK.acquire(blocking=False):
        return False
    p = context = page = None
    owner_probe = None
    registered = False
    failure = None
    crashed = False
    _window_phase("starting", 60)

    def browser_crashed(*_args):
        nonlocal crashed
        if not crashed:
            crashed = True
            _record_runtime_failure("browser", RuntimeError("renderer_crashed"))

    def _launch(udd):
        return p.chromium.launch_persistent_context(
            user_data_dir=udd,
            timeout=30000,
            headless=headless,
            accept_downloads=True,                     # ★ 아래 _wire_downloads 참고
            no_viewport=True,                          # 뷰포트를 실제 창 크기에 추종(리사이즈 시 흰 여백 방지)
            ignore_default_args=["--enable-automation"],   # '자동화 제어 중' 안내바 제거
            args=["--no-first-run", "--no-default-browser-check",
                  # --disable-features 는 하나만 유효(뒤 값이 앞을 덮음)라 아래 항목을 콤마로 **한 플래그에 병합**한다.
                  #  - DownloadBubble* : Chromium 자체 다운로드 말풍선(좌상단)을 끈다 — 저장·알림은 우리가 하고,
                  #    그 안내가 가리키는 임시 경로는 사용자에게 무의미(Playwright 임시 파일)라 두 번 말하게 된다.
                  #  - CalculateNativeWinOcclusion : 창을 최소화하면 Chromium 이 '가려짐'으로 보고 렌더 표면을
                  #    버려서, 단축키로 복구해도 리페인트 전까지 **흰 화면**만 뜬다(minimize→restore 버그). 끈다.
                  "--disable-features=DownloadBubble,DownloadBubbleV2,CalculateNativeWinOcclusion",
                  "--disable-backgrounding-occluded-windows",   # 최소화 중 렌더러 백그라운드화로 인한 미갱신 방지
                  "--window-size=1400,900", f"--app={_BOOT_DATA_URL}"],  # 앱 모드 + 즉시 부팅로더
        )

    try:
        _check_server(server)
        appmain.note_window_opened()  # Include startup so another click requests focus, not another owner.
        registered = True
        p = sync_playwright().start()
        # Never fall back to an empty profile: drafts and pending mutation identifiers live here.
        context = _launch(str(_appwin_profile()))
        owner_probe = BrowserOwnerProbe(p, context)
        try:
            # Only the local app origin may read clipboard text; SSO/Jira pages get no grant.
            context.grant_permissions(["clipboard-read"], origin=url.rstrip("/"))
        except Exception:
            pass  # Unsupported browsers retain their normal permission flow.
        _window_phase("starting", 60)
        page = context.pages[0] if context.pages else context.wait_for_event("page", timeout=5000)
        if callable(getattr(page, "on", None)):
            page.on("crash", browser_crashed)
        _wire_external_links(context, page)
        dlq = _wire_downloads(context)
        if not _navigate_app(page, url, server):
            reason = "renderer_crash" if crashed else owner_probe.failure_reason()
            if reason:
                raise RuntimeError(reason)
            return False
        from app.infra.settings import STATIC_DIR
        ico_path = str(STATIC_DIR / "favicon.ico")
        print(f"Lake Task Manager - {url}  (env={s.jira_env})")
        if on_ready:
            try:
                on_ready()
            except Exception:
                pass
        # App-root's activity probe and backend keepalive own quiet startup recovery.
        # Do not occupy this window owner with an interactive attempt before a user asks.
        i = 0
        while not page.is_closed():
            if crashed:
                raise RuntimeError("App browser renderer crashed")
            _window_phase("running", 15)
            _check_server(server)
            if appmain._login_requested.is_set():
                _window_phase("login", 360)
                try:
                    _run_pending_login(s, page, context, appmain, p=p)
                finally:
                    _window_phase("running", 15)
            if appmain.consume_focus_request():         # 재실행/트레이 '앱 열기' 가 이 창을 앞으로
                try:
                    page.bring_to_front()               # ★ 반드시 이 창의 스레드에서(Playwright 스레드 고정)
                except Exception:
                    pass
            _drain_downloads(context, dlq)              # 받아 둔 다운로드를 여기서(메인 스레드) 저장
            if i < 16:                                  # ~8초 동안 창 아이콘 재적용(favicon 덮어쓰기 대비)
                _set_window_icon_win(ico_path)
            i += 1
            # ★★ 여기서 그냥 time.sleep 만 돌면 **다운로드 저장도, _openExternal 바인딩도 영영
            #     실행되지 않는다.** Playwright 동기 API 는 우리가 Playwright 호출 안에 있는
            #     동안에만 이벤트(download, expose_function 호출)를 넘겨주기 때문이다.
            #     실제로 그 탓에 앱 창에서 첨부가 임시 폴더에 해시 이름으로 남고(저장 훅 미실행),
            #     '새 창에서 열기' 도 아무 반응이 없었다(바인딩 미실행).
            #
            #     그렇다고 page.wait_for_timeout 을 쓰면 절전 등으로 파이프가 먹통일 때 영원히
            #     멈춘다(트레이가 창을 죽은 걸로 못 알아챘던 문제). 그래서 **타임아웃이 있는**
            #     대기로 이벤트를 펌프한다. 드라이버 오류는 이 소유자를 종료해야 한다.
            #     오류 뒤 cached is_closed()만 폴링하면 창 수가 영원히 살아 있게 남는다.
            try:
                context.wait_for_event("close", timeout=400)
                break
            except PWTimeoutError:
                continue
        reason = "renderer_crash" if crashed else owner_probe.failure_reason()
        if reason:
            raise RuntimeError(reason)
        return True
    except Exception as error:
        reason = "renderer_crash" if crashed else owner_probe.failure_reason() if owner_probe is not None else None
        if not reason and page is not None and page.is_closed():
            return False  # User closed the window during a pending Playwright operation.
        if not crashed:
            _record_runtime_failure("window", error)
        failure = WindowSessionFailure(reason or "browser_error")
        raise failure from error
    finally:
        _window_phase("closing", 60)
        cleanup_confirmed, cleanup_error = False, None
        try:
            if registered:
                try:
                    appmain.note_window_closed()
                except Exception as error:
                    _record_runtime_failure("window_bookkeeping", error)
            # Sync Playwright cleanup must stay on its owner thread. A genuinely stuck owner
            # retains the profile lease until process recovery; it must not create a second owner.
            for closer in ((context.close,) if context is not None else ()) + ((p.stop,) if p is not None else ()):
                try:
                    closer()
                except Exception as error:
                    cleanup_error = error
                    _record_runtime_failure("window_cleanup", error)
            cleanup_confirmed = cleanup_error is None or (owner_probe is not None and owner_probe.cleanup_confirmed())
        finally:
            if owner_probe is not None:
                try:
                    owner_probe.close()
                except Exception:
                    pass
            if cleanup_confirmed:
                if failure is not None:
                    failure.cleanup_confirmed = True
                    _window_phase("recovering", 60)
                else:
                    _window_phase("closed")
                _APP_WINDOW_LOCK.release()
            else:
                # Preserve the lease when cleanup failed or was interrupted.
                # Only process recovery may replace this uncertain profile owner.
                _window_phase("failed")
                if cleanup_error is not None:
                    raise WindowSessionFailure("cleanup_failed") from cleanup_error


def _run_window_with_recovery(s, *, auto_login=False, on_ready=None, server=None, stop_event=None):
    from app.launcher.window_recovery import run_window_recovery
    first_attempt = True

    def session(*, on_ready):
        nonlocal first_attempt
        login = auto_login and first_attempt
        first_attempt = False
        return _window_session(s, auto_login=login, on_ready=on_ready, server=server)

    def stopping():
        return server is not None and (server.should_exit or server._ltm_stopped.is_set())

    return run_window_recovery(session, should_stop=stopping, stop_event=stop_event,
        on_ready=on_ready, phase=_window_phase, record=_record_browser_recovery)


def _run_app_window(s):
    """[비-트레이 폴백] 서버 + 앱 창 1개. 창 닫으면 서버도 종료(기존 동작)."""
    server = _serve_bg(s, wait=False)                  # 창 먼저 뜨게 non-blocking
    _warm_session_bg(s)                                # SSO 세션 미리 데우기(창 기동과 병렬)
    import app.main as appmain
    appmain.set_runtime_health_hook(_runtime_status)
    _run_window_with_recovery(s, auto_login=True, on_ready=_hide_console_win, server=server)
    try:
        server.should_exit = True
    except Exception:
        pass


def _run_tray(s):
    """[트레이 상주] 백엔드는 상시 유지, 앱 창은 트레이 메뉴로 열고/닫는다.
    창을 닫아도 서버·트레이는 살아있고 [앱 열기]로 재오픈. 종료는 트레이 [종료]로만."""
    import pystray
    from PIL import Image
    from app.infra.settings import STATIC_DIR

    server = _serve_bg(s, wait=False)                  # 백엔드 상시(창과 독립)
    window_stop = threading.Event()
    _warm_session_bg(s)                                # SSO 세션 미리 데우기(창 기동과 병렬)
    threading.Thread(target=_ensure_start_menu_shortcut, name="start-menu-shortcut", daemon=True).start()

    # Debounce clicks as well as keeping the actual browser owner lease until cleanup completes.
    _open = {"t": 0.0, "ready": True}
    _OPEN_WAIT = 15.0      # 창이 뜨기 전: Chromium 기동에 몇 초 걸린다. 그 사이 클릭은 다 같은 뜻이다.
    _OPEN_MIN = 1.5        # 창이 뜬 뒤: 트레이 더블클릭 한 번이 두 개로 세어지는 것만 막는다.

    def open_window(initial=False):
        """[앱 열기] — 창을 하나 연다. 연달아 누른 것은 한 번으로 친다.

        트레이 아이콘은 한 번 눌러도 이벤트가 여러 번 오고(기본 항목 + 더블클릭), 창이 뜨기까지
        몇 초 걸려 사용자는 '안 눌렸나' 하고 또 누른다. 그대로 두면 창이 서너 개 뜬다.
        """
        if window_stop.is_set() or server.should_exit:
            return
        now = time.monotonic()
        gap = now - _open["t"]
        if gap < (_OPEN_MIN if _open["ready"] else _OPEN_WAIT):
            print("[tray] 앱 창을 이미 여는 중입니다 — 중복 클릭 무시")
            return
        _open["t"], _open["ready"] = now, False

        def ready():
            _open["ready"] = True
            # 앱 창이 실제로 떴다 → run.bat 콘솔을 숨긴다(최초 1회). 그 전(셋업/기동)엔 콘솔이 보인다.
            if not _open.get("console_hidden"):
                _open["console_hidden"] = True
                _hide_console_win()

        def run():
            try:
                _run_window_with_recovery(s, auto_login=initial, on_ready=ready, server=server,
                                          stop_event=window_stop)
            except Exception as e:                     # 조용히 죽지 않게 로그는 남긴다
                print("app window error:", e)
            finally:
                _open["ready"] = True                  # 실패해도 다음 클릭은 받아야 한다
        threading.Thread(target=run, name="app-window", daemon=True).start()

    # 단일 인스턴스: 재실행(런처 재기동)이 백엔드에 '창 열기/포커스' 를 요청하면 이 hook 으로 연다.
    # (살아있는 창이 있으면 백엔드가 대신 focus 이벤트를 세워, 창 루프가 bring_to_front 한다.)
    import app.main as _appmain
    _appmain.set_open_window_hook(open_window)

    # 전역 단축키 Ctrl+Alt+Space — 앱 창을 '지금 보고 있는 모니터'로 불러온다(없으면 연다).
    _register_global_hotkey(lambda: _summon_to_current(_appmain.request_focus_or_open))

    # ── 서비스별 SSO 인증 상태 ────────────────────────────────────────────
    # 인증 여부의 **단일 원천은 백엔드**다(같은 프로세스의 provider 로 실제 호출해 본다).
    # 트레이는 그 결과를 비추기만 한다 — 메뉴가 열릴 때 조회하면 그동안 트레이가 멎으므로
    # 백그라운드에서 주기적으로 채워 두고, 메뉴는 캐시된 값을 즉시 그린다.
    _sso = {}            # {서비스명: True(인증) | False(로그인 필요) | None(미설정)}
    _probe = {"running": False}

    def probe_sso():
        if s.jira_env != "prod":
            return
        try:
            from app.main import _probe_service
        except Exception:
            return
        for svc in getattr(s, "services", []):
            if not svc.get("configured"):
                _sso[svc["name"]] = None
                continue
            try:
                _sso[svc["name"]] = bool(_probe_service(svc).get("authenticated"))
            except Exception:
                _sso[svc["name"]] = False

    def probe_sso_async(icon=None):
        """트레이 UI 스레드는 네트워크를 절대 기다리지 않는다(중복 요청은 하나로 합친다)."""
        if _probe["running"]:
            return
        _probe["running"] = True

        def run():
            try:
                probe_sso()
            finally:
                _probe["running"] = False
                if icon is not None:
                    try:
                        icon.update_menu()
                    except Exception:
                        pass

        threading.Thread(target=run, name="sso-probe-manual", daemon=True).start()

    def sso_poller(icon):
        # 매분 인증 상태를 확인한다 — 이게 곧 **keep-warm** 이다. 살아 있는 세션에 주기적으로
        # 인증 요청을 보내 유휴 만료를 늦춘다. 죽었으면(리다이렉트만으로 살릴 수 있는 경우)
        # 조용히 다시 세운다 — 사용자가 아무것도 안 눌러도 세션이 스스로 복구된다.
        # ★ probe_sso 는 provider 큐(Playwright 전용 스레드)로 도는 인증 GET 이라 **그 자체가
        #   keep-warm** 이다 — 매분 살아 있는 세션에 요청을 보내 유휴 만료를 늦춘다.
        #   여기서 컨텍스트를 직접 만지면 안 된다: Playwright 동기 API 는 자기를 만든 스레드에서만
        #   써야 해서, 다른 스레드에서 ctx.request/storage_state 를 부르면
        #   "cannot switch to a different thread" 로 터진다(앱 시작 때 그 에러가 났다).
        while True:
            probe_sso()
            try:
                icon.update_menu()
            except Exception:
                pass
            time.sleep(60)

    def login_service(name, base):
        """Use the UI/MCP login queue so the tray cannot open a duplicate login window."""
        _appmain.request_service_login(name.lower())

    def sso_items():
        """서비스별 메뉴 항목 — 상태 표시 + 클릭하면 그 서비스만 로그인."""
        if s.jira_env != "prod":
            return [pystray.MenuItem(f"SSO 없음 (env={s.jira_env})", None, enabled=False)]
        # ★ pystray 는 콜백의 인자 개수를 검사한다(기본값 인자도 센다) → 기본인자 트릭 대신
        #   클로저 팩토리로 서비스명을 가둔다.
        def item_for(name, base):
            def label(item):
                st = _sso.get(name)
                if _appmain._login_requests.status(name.lower())["pending"]:
                    return f"  … {name} 로그인 중"
                if st is None:
                    return f"  – {name} (미설정)"
                return f"  ● {name} 인증됨" if st else f"  ○ {name} — 클릭해 로그인"

            def on_click(icon, item):
                if _sso.get(name) is None:
                    return                       # 미설정 서비스는 열 창이 없다
                threading.Thread(target=login_service, args=(name, base),
                                 name="sso-login-" + name, daemon=True).start()

            def enabled(item):
                return _sso.get(name) is not None

            return pystray.MenuItem(label, on_click, enabled=enabled)

        return [item_for(svc["name"], svc["base"]) for svc in getattr(s, "services", [])]

    # 트레이 아이콘 이미지 (png 우선)
    img = None
    for cand in ("icon.png", "favicon.ico"):
        try:
            img = Image.open(str(STATIC_DIR / cand))
            break
        except Exception:
            continue

    def on_open(icon, item):
        # 트레이 [앱 열기]도 '이미 떠 있으면 포커스, 없으면 새 창' 으로 통일한다.
        import app.main as appmain
        appmain.request_focus_or_open()

    def on_autostart(icon, item):
        def update():
            _set_autostart(not _autostart_enabled())
            autostart_state["enabled"] = _autostart_enabled()
            icon.update_menu()
        run_tray_job("autostart", update)

    def restart(icon):
        from app.launcher.lifecycle import request_lifecycle
        if request_lifecycle("restart"):
            return  # Parent launches outside our job and reclaims the entire old tree.
        # 업데이트 후 재기동 — run.bat 을 새 콘솔로 (2초 뒤 시작해 현재 인스턴스가 포트를 놓게 함).
        # run.bat 이 **최신 릴리즈 태그 확인 → 소스 교체** + venv/deps + 앱 재기동을 한다.
        # (예전엔 git pull 이었다. 지금은 git 없는 유저도 같은 경로로 업데이트된다.)
        # 그 뒤 현재 인스턴스는 종료.
        launched = False
        try:
            bat = _launcher_bat()
            if bat.exists() and sys.platform.startswith("win"):
                import subprocess
                # ★ 명령을 **문자열 한 줄**로 넘긴다. 리스트로 주면 subprocess 가 run.bat 경로를
                #   \"…\" 로 이스케이프하는데, cmd.exe 는 그 백슬래시-따옴표를 못 읽어 경로가 깨져
                #   run.bat 이 **실행되지 않았다**(=앱은 꺼지는데 재시작이 안 됨). 문자열로 주면
                #   cmd 가 `timeout … & "경로"` 를 그대로 파싱한다(경로 공백도 따옴표로 안전).
                cmd = 'cmd /c timeout /t 2 /nobreak >nul & "%s"' % str(bat)
                # LAKE_RESTART=1 로 재기동을 표시한다 → 새 인스턴스는 단일 인스턴스 억제를
                # 건너뛰고(내가 새 인스턴스가 돼야 함), 종료 중인 이 인스턴스의 포트가 풀릴 때까지
                # 잠깐 기다린다. 안 그러면 새 인스턴스가 "이미 떠 있음"으로 오판해 창만 열고 종료해,
                # 결국 둘 다 사라진다(=업데이트 후 아무것도 안 뜸).
                env = dict(os.environ, LAKE_RESTART="1")
                env.pop("LAKE_SUPERVISED_WORKER", None)
                subprocess.Popen(cmd, cwd=str(bat.parent), env=env,
                                 creationflags=0x00000010)   # CREATE_NEW_CONSOLE (독립 실행)
                launched = True
        except Exception as e:
            print(f"[tray] 재시작 런처 실행 실패: {e}", file=sys.stderr, flush=True)
        if not launched:
            # 런처를 못 띄웠으면 **끄지 않는다** — 끄기만 하면 사용자는 '업데이트 후 재시작' 을
            # 눌렀는데 앱이 그냥 사라진 것으로 겪는다. 계속 켜 둔 채 원인(런처 경로)을 남긴다.
            print("[tray] run.bat 을 찾지 못해 재시작을 건너뜁니다(앱은 유지).", file=sys.stderr, flush=True)
            return
        try:
            window_stop.set()
            server.should_exit = True
        except Exception:
            pass
        icon.stop()

    def on_restart(icon, item):
        run_tray_job("restart", lambda: restart(icon))

    def health_snapshot():
        native = _runtime_status(tray_probe)
        app_healthy = bool(server.started and not server.should_exit and native["healthy"]
                           and app_responding(s.app_port))
        return {"app": {"state": "healthy" if app_healthy else "unresponsive", "port": s.app_port},
                "mcp": _appmain._local_mcp.transport_host.health_snapshot()}

    from app.launcher.health_status import app_responding, show_health_status

    def on_health(icon, item):
        run_tray_job("health", lambda: show_health_status(health_snapshot()))

    def on_quit(icon, item):
        from app.launcher.lifecycle import request_lifecycle
        if request_lifecycle("quit"):
            return  # Keep the worker alive until its owner consumes the request.
        window_stop.set()
        try:
            server.should_exit = True
        except Exception:
            pass
        icon.stop()

    # 빠른 열기 단축키 — 설정 페이지와 같은 pref. 고르면 저장 + 즉시 재등록(재시작 불필요).
    HK_OPTS = [("Alt + Space", "alt+space"), ("Ctrl + Alt + Space", "ctrl+alt+space"), ("Ctrl + Alt + J", "ctrl+alt+j")]

    _tray_jobs = set()
    _tray_jobs_lock = threading.Lock()
    autostart_state = {"enabled": False}

    def run_tray_job(name, operation):
        # A slow filesystem, COM shortcut creation or process launch must not block Quit/Open.
        with _tray_jobs_lock:
            if name in _tray_jobs:
                return
            _tray_jobs.add(name)
        def run():
            try:
                operation()
            except Exception as error:
                print(f"[tray] {name}: {error}", file=sys.stderr, flush=True)
            finally:
                with _tray_jobs_lock:
                    _tray_jobs.discard(name)
        threading.Thread(target=run, name="tray-" + name, daemon=True).start()

    def _cur_hotkey():
        try:
            return get_settings().quick_open_hotkey
        except Exception:
            return "ctrl+alt+space"

    def hotkey_items():
        # pystray 는 콜백 인자 개수를 검사 → 기본인자 트릭 대신 클로저 팩토리로 조합을 가둔다.
        def item_for(label, spec):
            def on_click(icon, item):
                def update():
                    try:
                        get_settings().set_quick_open_hotkey(spec)
                    except Exception:
                        pass
                    set_hotkey_live(spec)
                    icon.update_menu()
                run_tray_job("hotkey", update)

            def checked(item):
                return _cur_hotkey() == spec
            return pystray.MenuItem(label, on_click, checked=checked, radio=True)
        return [item_for(l, sp) for l, sp in HK_OPTS]

    restart_item = pystray.MenuItem("업데이트 후 재시작", on_restart)
    quit_item = pystray.MenuItem("종료", on_quit)
    menu = pystray.Menu(
        pystray.MenuItem("앱 열기", on_open, default=True),
        pystray.MenuItem("상태 확인", on_health),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("SSO 인증", pystray.Menu(lambda: sso_items())),
        pystray.MenuItem("SSO 상태 새로고침", lambda icon, item: probe_sso_async(icon)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("빠른 열기 단축키", pystray.Menu(lambda: hotkey_items())),
        restart_item,
        pystray.MenuItem("컴퓨터 시작 시 자동 실행", on_autostart,
                         checked=lambda item: autostart_state["enabled"]),
        pystray.Menu.SEPARATOR,
        quit_item,
    )
    from app.launcher.tray_process import ProcessTrayIcon
    icon = ProcessTrayIcon("lake-task-manager", img, "Lake Task Manager", menu,
                          urgent_items=(restart_item, quit_item))
    def refresh_autostart():
        autostart_state["enabled"] = _autostart_enabled()
        icon.update_menu()
    run_tray_job("autostart", refresh_autostart)
    _appmain.set_restart_hook(lambda: on_restart(icon, None))   # UI '업데이트' 버튼 → 트레이 재시작과 동일 경로
    _appmain.set_quit_hook(lambda: on_quit(icon, None))         # 새 run.bat 이 '옛 버전이니 빠져라' 로 호출 → 조용히 종료
    def _on_hotkey_pref(spec):                                  # 설정 페이지에서 단축키 바꾸면:
        set_hotkey_live(spec)                                  #   ① 전역 단축키 즉시 재등록
        try:
            icon.update_menu()                                 #   ② 트레이 서브메뉴 체크 표시도 즉시 갱신
        except Exception:
            pass
    _appmain.set_hotkey_hook(_on_hotkey_pref)
    threading.Thread(target=sso_poller, args=(icon,), name="sso-poller", daemon=True).start()
    print(f"Lake Task Manager - 트레이 상주 (env={s.jira_env}). 창을 닫아도 백엔드는 유지됩니다.")
    open_window(initial=True)                          # 시작 시 창 1개 오픈
    runtime_failure = []
    tray_probe = {"healthy": True, "at": time.monotonic(), "unhealthySince": None}
    _appmain.set_runtime_health_hook(lambda: _runtime_status(tray_probe))

    def monitor_tray():
        failures = 0
        while not server.should_exit:
            answer = _probe_tray_pump(icon)
            failures = failures + 1 if answer is False else 0
            _update_tray_probe(tray_probe, failures < 3)
            if server._ltm_stopped.wait(2):
                return

    def monitor_server():
        try:
            _wait_server_ready(server, s)
            server._ltm_stopped.wait()
            if not server.should_exit:
                _check_server(server)
        except Exception as error:
            runtime_failure.append(error)
            window_stop.set()
            server.should_exit = True
            icon.stop()

    def setup(icon):
        icon.visible = True
        threading.Thread(target=monitor_server, name="server-monitor", daemon=True).start()
        threading.Thread(target=monitor_tray, name="tray-monitor", daemon=True).start()

    icon.run(setup=setup)  # Start monitoring only after the tray message loop is ready.
    window_stop.set()
    if runtime_failure:
        raise runtime_failure[0]


def _run_plain(s):
    """폴백: 기본 브라우저로 열고 서버는 블로킹 실행(종료는 Ctrl+C 또는 창 닫기)."""
    import webbrowser
    url = f"http://localhost:{s.app_port}/"
    print(f"Lake Task Manager - {url}  (env={s.jira_env})  [종료: Ctrl+C]")
    threading.Thread(target=lambda: (time.sleep(1.5), webbrowser.open(url)), daemon=True).start()
    uvicorn.run("app.main:app", host=s.app_host, port=s.app_port, log_level="info", proxy_headers=False)


def _run_hot_reload(s):
    """개발 서버: Python·설정·프론트 자산 변경을 감시해 worker를 교체한다."""
    import webbrowser
    from watchfiles import run_process

    source_root = Path(__file__).resolve().parent
    watch_dirs = [source_root / "app", source_root / "config"]
    url = f"http://localhost:{s.app_port}/"
    print(f"Lake Task Manager dev - {url}  (env={s.jira_env}, hot reload)  [종료: Ctrl+C]")
    threading.Thread(target=lambda: (time.sleep(1.5), webbrowser.open(url)), daemon=True).start()
    # Codex sandbox·네트워크 드라이브처럼 native filesystem event가 전달되지 않는 환경도
    # 같은 동작을 보장한다. 300ms polling은 개발 모드에만 적용된다.
    os.environ["WATCHFILES_FORCE_POLLING"] = "true"
    run_process(
        *watch_dirs,
        target=_serve_hot_reload_worker,
        args=(s.app_host, s.app_port),
        target_type="function",
        ignore_permission_denied=True,
    )


def _serve_hot_reload_worker(host, port):
    """watchfiles가 변경 때마다 새로 띄우는 Uvicorn worker."""
    uvicorn.run("app.main:app", host=host, port=port, log_level="info", proxy_headers=False)


def _supervise_runtime(s, *, hide_console):
    """All normal modes share owned-process recovery; reload keeps its watcher."""
    from app.launcher.supervisor import WORKER_ENV, run_supervisor
    if os.environ.get(WORKER_ENV):
        return
    from app.infra.settings import CACHE_DIR
    from app.infra.runtime_diagnostics import RuntimeLog
    from app.launcher.recovery_control import RecoveryControl
    runtime_log = RuntimeLog(CACHE_DIR / "logs" / "runtime", "supervisor")
    recovery_control = RecoveryControl()
    try:
        raise SystemExit(run_supervisor(
            [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
            cwd=os.getcwd(), env=dict(os.environ),
            base_url=f"http://127.0.0.1:{s.app_port}", record=runtime_log.record,
            persistent_recovery=True, recovery_control=recovery_control,
            on_ready=_hide_console_win if hide_console else None, on_failure=_show_console_win))
    finally:
        recovery_control.close()
        runtime_log.close()


def _ensure_deps() -> None:
    """빠진 의존을 **앱이 스스로** 채운다. 실패해도 앱은 그대로 뜬다(최선 노력).

    왜 여기냐 — 설치를 결정하는 곳이 **런처가 아니라 앱이어야 하는 경우**가 있다.

      · 런처(배포 repo `bin/run-core.ps1`)는 `.venv/.setup_done` 가 있으면
        `import pystray, PIL, playwright, multipart` 만 찍어 보고 **pip 를 아예 건너뛴다.**
        그 목록에 없는 패키지를 requirements.txt 에 새로 넣어도 기존 사용자에게는
        영원히 안 깔린다(실측: 에이전트 의존을 합쳤는데 prod 에서 "아직 설치되지
        않았습니다"가 그대로 떴다).
      · 런처를 고쳐도 소용이 없다. 런처는 **배포 repo** 에 있고 그 repo 가 낡은 사용자에게는
        고친 런처가 안 간다(사용자 지적). 반면 **앱 소스는 릴리즈 태그로 항상 최신**이다.

    > ★ 자동으로 갱신되는 쪽에 자가 치유를 둔다. 갱신이 안 되는 쪽에 두면 그 로직 자체가
    >   낡은 채로 남는다.

    같은 버전으로 한 번 실패했으면 다시 시도하지 않는다 — 폐쇄망에서 매번 몇 분씩 pip 가
    붙들고 있으면 그게 더 나쁘다. `run.bat setup` 이나 새 버전이 그 표식을 지운다.
    """
    import importlib.util
    # Older launchers only probe a few top-level packages; a missing transitive
    # dependency can otherwise survive every update despite requirements.txt.
    required = ["langgraph", "langchain_core", "faiss", "dotenv"]
    if sys.platform.startswith("win"):
        required.append("win32api")
    missing = [m for m in required if importlib.util.find_spec(m) is None]
    if not missing:
        return                                  # 이미 있다 — 평소 기동에 비용 0
    try:
        from app.infra.settings import APP_ROOT, CACHE_DIR
        req = Path(APP_ROOT) / "lake-task-manager" / "requirements.txt"
        if not req.is_file():
            req = Path(__file__).with_name("requirements.txt")
        if not req.is_file():
            return
        stamp = Path(CACHE_DIR) / ".deps-attempt"
        sig = f"{req.stat().st_mtime_ns}:{sys.version_info[:2]}"
        if stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == sig:
            return                              # 이 목록으로는 이미 해 봤다
        print("  - 앱 실행에 필요한 누락 패키지를 설치합니다 (처음 한 번, 몇 분 걸립니다) ...",
              flush=True)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(sig, encoding="utf-8")   # **먼저** 남긴다 — 중간에 죽어도 무한 재시도 방지
        import subprocess
        from importlib import metadata
        pip = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
        r = None
        if "dotenv" in missing:
            try:
                metadata.distribution("python-dotenv")
            except metadata.PackageNotFoundError:
                pass
            else:
                # pip considers surviving dist-info "already satisfied" even if
                # module files disappeared. Repair only this package at our pin.
                dotenv_pin = next(line.split("#", 1)[0].strip()
                                  for line in req.read_text(encoding="utf-8").splitlines()
                                  if line.strip().startswith("python-dotenv=="))
                r = subprocess.run([*pip, "--force-reinstall", "--no-deps", dotenv_pin],
                                   timeout=1800)
        if r is None or r.returncode == 0:
            r = subprocess.run([*pip, "-r", str(req)], timeout=1800)
        if r.returncode == 0:
            importlib.invalidate_caches()
            for module in required:
                importlib.import_module(module)  # pip success alone does not prove repair
            stamp.unlink(missing_ok=True)         # 성공 — 표식을 지워 다음 변경 때 다시 본다
            print("  - 누락 패키지 설치 완료.", flush=True)
        else:
            print(f"  - 설치를 마치지 못했습니다(코드 {r.returncode}). "
                  f"일부 기능이 동작하지 않을 수 있습니다.\n"
                  f"    직접 설치: \"{sys.executable}\" -m pip install -r \"{req}\"", flush=True)
    except Exception as e:                        # noqa: BLE001 — 설치 실패가 앱을 막으면 안 된다
        print(f"  - 누락 패키지 복구를 마치지 못했습니다({str(e)[:120]}).", flush=True)


def main():
    if "--mcp-stdio" in sys.argv[1:]:
        # Packaged clients must proxy only, before dependency installation, login,
        # singleton signalling or opening the application window.
        from app.local_mcp.stdio import main as mcp_stdio
        mcp_stdio()
        return
    from app.infra.runtime_diagnostics import install_exception_hooks
    from app.infra.settings import CACHE_DIR
    install_exception_hooks(CACHE_DIR / "logs" / "runtime",
                            role="worker" if os.getenv("LAKE_SUPERVISED_WORKER") else "launcher")
    # Windows 콘솔(cp949)에서도 유니코드 출력이 크래시하지 않도록 utf-8 로 강제.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

    _ensure_deps()

    s = get_settings()

    # prod SSO 1회 로그인:  python run.py login
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        _sso_login(s)
        return

    dev_reload = "--reload" in sys.argv[1:]
    if dev_reload and s.jira_env == "prod":
        raise SystemExit("[runtime] --reload는 mock/local 개발 환경에서만 사용할 수 있습니다.")

    if os.getenv("LAKE_RESTART"):
        # 업데이트 후 재기동: 직전 인스턴스가 포트를 놓을 때까지 기다린 뒤 같은 설정 포트로 기동.
        if not _prepare_restart(s):
            raise SystemExit(f"[runtime] 고정 포트 {s.app_port}의 기존 인스턴스가 종료되지 않았습니다.")
    elif _signal_existing_instance(s):
        # 단일 인스턴스: 이미 떠 있으면 그 인스턴스에 창을 띄우/포커스 시키고 끝낸다(새 백엔드 안 띄움).
        # (시작프로그램/바로가기 재실행 시 백엔드가 두 개 뜨거나 창이 여러 개 나는 것을 막는다.)
        return

    if _port_is_listening(s.app_port):
        # 고정 포트를 다른 프로그램이 쓰면 임의 포트로 우회하지 않는다. 어느 주소가 진짜 LTM인지
        # 모호해지는 것보다 원인을 명시하고 중단하는 편이 안전하다.
        raise SystemExit(f"[runtime] LTM 고정 포트 {s.app_port}를 다른 프로세스가 사용 중입니다.")

    # Task Manager의 이미지 이름은 Python 코드의 title이 아니라 실행 파일명에서 온다.
    # 기존 인스턴스/포트 확인을 마친 뒤 named launcher로 실행 주체를 전환한다.
    if not os.environ.get("LAKE_SUPERVISED_WORKER"):
        reexec_with_process_name(s.jira_env)

    if dev_reload:
        _run_hot_reload(s)
        return

    if s.jira_env == "prod":
        state = APP_ROOT / s.jira_state_path
        if not state.exists():
            print(f"[prod] SSO 세션이 없습니다({state}). 앱 화면의 'SSO 로그인' 버튼을 누르세요.")

    # 앱 창 모드 (playwright 있고, 끄지 않았으면).
    use_window = os.getenv("LAKE_NO_WINDOW") not in ("1", "true", "True")
    if use_window:
        try:
            import playwright.sync_api  # noqa: F401
        except Exception:
            use_window = False
    if not use_window:
        _supervise_runtime(s, hide_console=False)
        _run_plain(s)
        return

    # 트레이 상주 모드 (pystray 있고, Windows 이고, 끄지 않았으면) — 창 닫아도 백엔드 유지.
    use_tray = os.getenv("LAKE_NO_TRAY") not in ("1", "true", "True") and sys.platform.startswith("win")
    if use_tray:
        try:
            import pystray  # noqa: F401
            from PIL import Image  # noqa: F401
        except Exception:
            use_tray = False
    _supervise_runtime(s, hide_console=use_window)
    if use_tray:
        _run_tray(s)         # icon.run() 이 블로킹; [종료] 시 반환
        os._exit(0)
    else:
        _run_app_window(s)   # 폴백: 창 닫으면 전체 종료(기존 동작)
        os._exit(0)          # 남은 스레드까지 확실히 정리하고 즉시 종료(=run.bat 도 함께 끝)


if __name__ == "__main__":
    main()
