"""Connection notices float with the existing toast stack without shifting the app."""
import pytest

from frontend.shell.test_login_recovery_ui import login_ui, static_server, _evidence  # noqa: F401


@pytest.mark.parametrize('width', [1280, 390])
def test_connection_toast_preserves_layout_and_compact_controls(login_ui, width):
    page, _state, calls, _held, expect = login_ui
    page.set_viewport_size({'width': width, 'height': 844})
    measure = """() => ['main','header.top','textarea'].map(s =>
      document.querySelector(s).getBoundingClientRect().toJSON())"""
    before = page.evaluate(measure)
    page.evaluate("window.dispatchEvent(new CustomEvent('need-login',{detail:{silentFailed:true}}))")
    notice = page.locator('.toaststack .login-notice')
    expect(notice).to_be_visible()
    assert page.evaluate(measure) == before
    boxes = notice.evaluate("""el => ({notice:el.getBoundingClientRect().toJSON(),
      button:el.querySelector('.toast-act').getBoundingClientRect().toJSON(),
      position:getComputedStyle(el.closest('.toaststack')).position,width:innerWidth})""")
    assert boxes['position'] == 'fixed'
    assert 0 <= boxes['notice']['left'] < boxes['notice']['right'] <= width
    assert 24 <= boxes['button']['height'] <= (32 if width < 600 else 28)
    assert page.locator('.toaststack').count() == 1
    page.evaluate("window.dispatchEvent(new CustomEvent('lake-toast',{detail:{title:'저장 완료',kind:'success'}}))")
    expect(page.locator('.toaststack .toast')).to_have_count(2)
    page.clock.run_for(300)
    cards = page.locator('.toaststack .toast').evaluate_all("els => els.map(el => el.getBoundingClientRect().toJSON())")
    assert cards[0]['top'] >= cards[1]['bottom']
    _evidence(page, f'connection-toast-{width}.png')
    notice.get_by_role('button', name='다시 시도', exact=True).click()
    assert calls.count('/api/login') == 1
    notice.get_by_role('button', name='이 알림 닫기', exact=True).click()
    expect(notice).to_have_count(0)
    expect(page.get_by_label('작성 중인 내용')).to_have_value('초안 유지')


def test_dismissed_pending_service_login_reopens_without_duplicate_request(login_ui):
    page, _state, calls, _held, expect = login_ui
    page.evaluate("window.dispatchEvent(new CustomEvent('request-service-login',{detail:{service:'jira'}}))")
    notice = page.locator('.toaststack .login-notice')
    expect(notice).to_be_visible()
    notice.get_by_role('button', name='이 알림 닫기', exact=True).click()
    expect(notice).to_have_count(0)
    page.evaluate("window.dispatchEvent(new CustomEvent('request-service-login',{detail:{service:'jira'}}))")
    expect(notice).to_be_visible()
    assert calls.count('/api/login') == 1


def test_status_toast_yields_to_login_and_recovers(login_ui):
    page, _state, _calls, _held, expect = login_ui
    page.route('**/api/status', lambda route: route.fulfill(json={'mode':'offline','needLogin':False}))
    page.clock.fast_forward(8001)
    status = page.locator('.toaststack .connection-status')
    expect(status).to_be_visible()
    page.evaluate("window.dispatchEvent(new CustomEvent('need-login',{detail:{silentFailed:true}}))")
    expect(status).to_have_count(0)
    page.locator('.login-notice').get_by_role('button', name='이 알림 닫기', exact=True).click()
    expect(status).to_be_visible()
    page.route('**/api/status', lambda route: route.fulfill(json={'mode':'ok','needLogin':False}))
    status.get_by_role('button', name='연결 다시 확인', exact=True).click()
    expect(status).to_have_count(0)


def test_explicit_service_queue_retains_priority_over_silent_jira_notice(login_ui):
    page, _state, calls, _held, expect = login_ui
    def login_route(service):
        def fulfill(route):
            if route.request.method == 'POST':
                route.fulfill(json={'service':service,'attemptId':service,'state':'running','pending':True})
            else:
                route.fulfill(json={'service':service,'attemptId':service,'state':'completed','succeeded':True})
        return fulfill
    for service in ['confluence', 'bitbucket']:
        page.route('**/api/login?service=' + service, login_route(service))
    page.evaluate("window.dispatchEvent(new CustomEvent('request-service-login',{detail:{service:'confluence'}}))")
    notice = page.locator('.login-notice')
    expect(notice).to_contain_text('Confluence 연결')
    page.evaluate("""() => {
      window.dispatchEvent(new CustomEvent('need-login',{detail:{silentFailed:true}}));
      window.dispatchEvent(new CustomEvent('request-service-login',{detail:{service:'bitbucket'}}));
    }""")
    expect(notice).to_contain_text('Confluence 연결')
    expect(notice).to_contain_text('1건 대기 중')
    page.clock.fast_forward(2001)
    expect(notice).to_contain_text('Bitbucket 연결')
    page.clock.fast_forward(2001)
    expect(notice).to_contain_text('Jira 연결')
    expect(notice.get_by_role('button', name='다시 시도', exact=True)).to_be_enabled()
    assert '/api/login' not in calls
