"""AI setup and editor failures keep drafts and hide provider details by default."""
from frontend.shell.test_request_notice_consumers import mount, notice_ui  # noqa: F401
from frontend.shell.test_local_mcp_ui import static_server  # noqa: F401
from support.request_notices import notice_details


def test_ai_config_write_failure_keeps_form_and_does_not_retry(notice_ui):
    page, expect = notice_ui
    page.route('**/api/agent/status', lambda route: route.fulfill(json={
        'configs': [{'id': 'cfg', 'name': 'Saved connection', 'provider': 'openai',
                     'chatModel': 'saved-model', 'authOk': False, 'modelsOk': False}],
        'activeConfigId': 'cfg'}))
    writes = []
    def fail_save(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=503, json={'error': 'PRIVATE_CONFIG_STACK_MARKER'})
    page.route('**/api/agent/configs/cfg', fail_save)
    mount(page, 'ui/AgentSettingsDialog', 'api.health = async () => ({env:"mock"});')
    field = page.locator('.ag-config-title input')
    expect(field).to_have_value('Saved connection')
    field.fill('Draft connection')
    page.get_by_role('button', name='저장하고 모델 확인', exact=True).click()
    notice = page.locator('.request-notice[data-kind="server"]')
    expect(notice).to_be_visible()
    expect(field).to_have_value('Draft connection')
    assert 'PRIVATE_CONFIG_STACK_MARKER' not in page.locator('body').inner_text()
    expect(notice.get_by_role('button', name='다시 불러오기', exact=True)).to_have_count(0)
    assert len(writes) == 1
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('PRIVATE_CONFIG_STACK_MARKER')


def test_ai_provider_auth_failure_hides_raw_detail_and_never_offers_jira_login(notice_ui):
    page, expect = notice_ui
    page.route('**/api/agent/status', lambda route: route.fulfill(json={
        'configs': [{'id': 'cfg', 'name': 'Provider connection', 'provider': 'openai',
                     'authOk': False, 'modelsOk': False}], 'activeConfigId': 'cfg'}))
    page.route('**/api/agent/configs/cfg', lambda route: route.fulfill(json={'ok': True}))
    probes = []
    def fail_probe(route):
        probes.append(route.request.method)
        route.fulfill(json={'ok': False, 'status': 401, 'error': 'PRIVATE_PROVIDER_AUTH_MARKER'})
    page.route('**/api/agent/configs/cfg/probe/auth', fail_probe)
    mount(page, 'ui/AgentSettingsDialog', 'api.health = async () => ({env:"mock"});')
    page.get_by_role('button', name='인증 정보 입력', exact=True).click()
    password = page.locator('.ag-back.inner input[type=password]')
    password.fill('fixture-api-key')
    page.get_by_role('button', name='저장하고 연결 확인', exact=True).click()
    notice = page.locator('.ag-back.inner .request-notice[data-kind="auth"]')
    expect(notice).to_be_visible()
    expect(password).to_have_value('fixture-api-key')
    assert 'PRIVATE_PROVIDER_AUTH_MARKER' not in page.locator('body').inner_text()
    expect(page.get_by_role('button', name='Jira 로그인', exact=True)).to_have_count(0)
    assert page.evaluate('loginRequests') == []
    assert probes == ['POST']
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('PRIVATE_PROVIDER_AUTH_MARKER')


def test_settings_probe_failures_hide_raw_tooltips_and_login_only_selected_service(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/SettingsMenu', '''
      api.prefs = async () => ({});
      api.health = async () => ({});
      api.cached = path => path === '/api/me' ? {error:'PRIVATE_IDENTITY_MARKER',status:503} : null;
      api.raw = async path => path === '/api/dev/sso/Confluence'
        ? {configured:true,authenticated:false,status:401,detail:'PRIVATE_SSO_MARKER'}
        : {configured:false};
      api.login = async () => {throw new Error('Settings must delegate explicit service login');};
    ''')
    page.get_by_role('button', name='설정', exact=True).click()
    notice = page.locator('.setmenu-panel .request-notice[data-kind="auth"]')
    expect(notice).to_be_visible()
    assert 'PRIVATE_SSO_MARKER' not in page.locator('body').inner_text()
    assert 'PRIVATE_IDENTITY_MARKER' not in page.locator('body').inner_text()
    expect(page.locator('.sm-row[title*="PRIVATE_SSO_MARKER"]')).to_have_count(0)
    assert page.evaluate('loginRequests') == []
    notice.get_by_role('button', name='Confluence 로그인', exact=True).click()
    assert page.evaluate('loginRequests') == [{'service': 'confluence'}]
    expect(page.locator('.sm-state.off')).to_have_count(2)
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('PRIVATE_SSO_MARKER')


def test_ai_stream_http_failure_keeps_turn_and_uncertain_metadata_in_notice(notice_ui):
    page, expect = notice_ui
    calls = []
    def fail_stream(route):
        calls.append(route.request.post_data_json)
        route.fulfill(status=503, json={'error': 'PRIVATE_STREAM_STACK_MARKER',
                                      'uncertain': True, 'reason': 'request_timeout'})
    page.route('**/api/agent/chat/stream', fail_stream)
    mount(page, 'views/AgentView', '''
      api.prefs = async () => ({agentEnabled:true});
      api.health = async () => ({});
    ''')
    page.evaluate("() => {vm.text='Keep this request';vm.send();}")
    notice = page.locator('.agent-turn.agent .request-notice[data-kind="uncertain"]')
    expect(notice).to_be_visible()
    user_turn = page.locator('.agent-turn.user .agent-bubble.user')
    expect(user_turn).to_be_visible()
    expect(user_turn).to_have_text('Keep this request')
    assert 'PRIVATE_STREAM_STACK_MARKER' not in page.locator('body').inner_text()
    assert page.evaluate('vm.busy') is False
    assert page.evaluate('vm.turns[1].failure.status') == 503
    assert page.evaluate('vm.turns[1].failure.service') == 'ai'
    expect(notice.get_by_role('button', name='다시 불러오기', exact=True)).to_have_count(0)
    expect(notice.get_by_role('button', name='Jira 로그인', exact=True)).to_have_count(0)
    assert len(calls) == 1
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('PRIVATE_STREAM_STACK_MARKER')
