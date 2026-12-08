"""Request failures belong to the nearest dialog header, without moving input state."""
from frontend.ticket_dialog.test_ticket_updates_ui import updates_dialog, static_server  # noqa: F401
from frontend.shell.test_request_notice_consumers import notice_ui, mount  # noqa: F401


def test_ticket_failures_collect_below_heading_and_keep_title_editable(updates_dialog):
    page, _state, _failed, expect=updates_dialog
    history_calls=[]
    def history(route):
        history_calls.append(route.request.url)
        route.fulfill(status=503,json={'error':'HISTORY_HEADER_TRACE'}) if len(history_calls)==1 else route.fulfill(json=[])
    page.route('**/api/ticket/DL-1/timeline?*',history)
    page.route('**/api/issue/DL-1/comments**',lambda route:route.fulfill(status=403,json={'error':'COMMENTS_HEADER_TRACE'}))
    page.route('**/api/ticket/DL-1/editmeta',lambda route:route.fulfill(json={'summary':{'required':True}}))
    page.clock.resume()
    page.get_by_role('button',name='티켓 열기',exact=True).click()
    host=page.locator('.tkt-dlg > .dialog-notices')
    expect(host.locator('.request-notice')).to_have_count(2)
    expect(page.locator('.tkt-body .request-notice')).to_have_count(0)
    assert host.bounding_box()['y'] < page.locator('.tkt-body').bounding_box()['y']
    page.get_by_role('button',name='제목 수정',exact=True).click()
    page.locator('.tb-sum-input').fill('상단 오류 안내와 독립된 입력')
    host.locator('[data-kind=server]').get_by_role('button',name='다시 불러오기',exact=True).click()
    expect(host.locator('.request-notice')).to_have_count(1)
    expect(page.locator('.tb-sum-input')).to_have_value('상단 오류 안내와 독립된 입력')
    assert len(history_calls)==2


def test_nested_ai_dialog_failures_stay_in_their_own_header(notice_ui):
    page, expect=notice_ui
    page.add_style_tag(url='/styles/agent.css')
    page.route('**/api/agent/status',lambda route:route.fulfill(json={
        'configs':[{'id':'placement','name':'운영 보고 연결','provider':'openai','authOk':False,'modelsOk':False}],
        'activeConfigId':'placement'}))
    writes=[]
    def fail(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=503 if len(writes)==1 else 401,json={'error':'AI_HEADER_TRACE'})
    page.route('**/api/agent/configs/placement',fail)
    mount(page,'ui/AgentSettingsDialog','api.health=async()=>({env:"mock"});')
    page.get_by_role('button',name='저장하고 모델 확인',exact=True).click()
    outer=page.locator('.ag-config-dlg > .dialog-notices')
    expect(outer.locator('[data-kind=server]')).to_be_visible()
    page.get_by_role('button',name='인증 정보 입력',exact=True).click()
    password=page.locator('.ag-back.inner input[type=password]')
    password.fill('local-capture-key')
    page.get_by_role('button',name='저장하고 연결 확인',exact=True).click()
    inner=page.locator('.ag-back.inner .ag-dlg > .dialog-notices')
    expect(inner.locator('[data-kind=auth]')).to_be_visible()
    expect(outer.locator('.request-notice')).to_have_count(1)
    expect(inner.locator('.request-notice')).to_have_count(1)
    assert inner.bounding_box()['y'] < password.bounding_box()['y']
    expect(password).to_have_value('local-capture-key')
    assert len(writes)==2


def test_macro_lookup_failure_is_above_fields_and_empty_header_collapses(notice_ui):
    page, expect=notice_ui
    page.add_style_tag(url='/styles/confluence-macros.css')
    mount(page,'ui/ConfluenceMacroDialog',"""
      api.confluenceSearch=async()=>{throw Object.assign(new Error('MACRO_HEADER_TRACE'),{status:403});};
    """,{'initial':{'name':'include','config':{'params':{}}}})
    host=page.locator('.conf-macro-dialog > .dialog-notices')
    expect(host).to_have_count(1)
    assert host.bounding_box() is None or host.bounding_box()['height']==0
    query=page.get_by_placeholder('문서 제목 검색')
    query.fill('월간 데이터 운영 보고')
    expect(host.locator('[data-kind=permission]')).to_be_visible()
    assert host.bounding_box()['y'] < query.bounding_box()['y']
    expect(query).to_have_value('월간 데이터 운영 보고')
    assert 'MACRO_HEADER_TRACE' not in page.locator('body').inner_text()


def test_new_ai_connection_failure_is_reported_inside_the_add_dialog(notice_ui):
    page, expect=notice_ui
    page.add_style_tag(url='/styles/agent.css')
    page.route('**/api/agent/status',lambda route:route.fulfill(json={'configs':[]}))
    writes=[]
    def fail(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=503,json={'error':'ADD_CONNECTION_TRACE'})
    page.route('**/api/agent/configs',fail)
    mount(page,'ui/AgentSettingsDialog','api.health=async()=>({env:"mock"});')
    page.get_by_role('button',name='+ 추가',exact=True).click()
    page.get_by_role('button',name='추가',exact=True).click()
    inner=page.locator('.ag-back.inner .ag-dlg > .dialog-notices')
    expect(inner.locator('[data-kind=validation]')).to_be_visible()
    field=page.get_by_placeholder('예: 개인 OpenAI, 사내 AOAI')
    field.fill('실패해도 보존할 연결 이름')
    page.get_by_role('button',name='추가',exact=True).click()
    expect(inner.locator('[data-kind=server]')).to_be_visible()
    expect(field).to_have_value('실패해도 보존할 연결 이름')
    expect(page.locator('.ag-config-dlg > .dialog-notices .request-notice')).to_have_count(0)
    assert len(writes)==1


def test_field_lookup_failure_moves_to_dialog_header_and_keeps_known_options(notice_ui):
    page, expect=notice_ui
    page.evaluate('''async()=>{
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {default:Scope}=await import('/components/ui/DialogNoticeScope.js');
      const {default:Field}=await import('/components/ui/FieldEdit.js');
      const {api}=await import('/lib/api.js');
      api.options=async()=>{throw Object.assign(new Error('FIELD_LOOKUP_TRACE'),{status:503});};
      createApp({components:{Scope,Field},template:`<section class="owner-dialog"><h3>편집</h3><Scope>
        <Field ticket="DL-1" field="epic" value="DL-2" display="기존 Epic" local
          :choices="[{key:'DL-2',name:'기존 Epic',summary:'보존할 항목'}]" />
      </Scope></section>`}).mount('#app');
    }''')
    page.get_by_role('button',name='기존 Epic',exact=True).click()
    expect(page.locator('.owner-dialog > .dialog-notices [data-kind=server]')).to_be_visible()
    expect(page.locator('.fe-pop')).to_be_visible()
    expect(page.locator('.fe-i.epic').filter(has_text='보존할 항목')).to_be_visible()
    assert 'FIELD_LOOKUP_TRACE' not in page.locator('body').inner_text()
