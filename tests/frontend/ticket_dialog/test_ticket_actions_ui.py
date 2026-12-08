"""Real menu/dialog controls keep mutation identity and target the selected ticket."""
from urllib.parse import parse_qs, urlsplit

import pytest

from frontend.ticket_dialog.test_ticket_updates_ui import updates_dialog, static_server  # noqa: F401
from support.request_notices import notice_details


@pytest.mark.parametrize('entry', ['header', 'context'])
def test_clone_options_and_uncertain_retry_keep_the_same_request(updates_dialog, entry):
    page, state, _failed, expect = updates_dialog
    requests = []
    def clone(route):
        requests.append(route.request.post_data_json)
        if len(requests) == 1:
            route.fulfill(status=503, json={'error': '응답 확인 중', 'uncertain': True})
        else:
            route.fulfill(json={'ok': True, 'key': 'DL-5001', 'created': [{'key': 'DL-5001'}, {'key': 'DL-5002'}]})
    page.route('**/api/ticket/DL-1/clone', clone)
    page.evaluate("() => { window.created=[]; window.addEventListener('lake-open-ticket', e=>created.push(e.detail.key)); }")
    page.clock.resume()
    if entry == 'header':
        page.get_by_role('button', name='티켓 열기', exact=True).click()
        page.get_by_role('button', name='티켓 작업', exact=True).click()
    else:
        page.route('**/api/ticket/DL-1/menu', lambda route: route.fulfill(json={
            'summary': '원본 제목', 'mayEdit': True, 'transitions': [], 'childTypes': []}))
        page.evaluate("""async () => {
          const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
          const {default:TicketMenu}=await import('/components/ui/TicketMenu.js');
          const el=document.createElement('div');document.body.append(el);createApp(TicketMenu).mount(el);
          const ticket=document.createElement('button');ticket.className='tkt';ticket.dataset.key='DL-1';
          ticket.textContent='우클릭 티켓';document.body.append(ticket);
        }""")
        page.get_by_role('button', name='우클릭 티켓').click(button='right')
    page.get_by_text('티켓 복제', exact=True).click()
    dialog = page.locator('.ticket-action-dialog')
    expect(dialog.get_by_label('하위 티켓도 복제')).not_to_be_checked()
    dialog.get_by_label('새 티켓 제목').fill('검토한 복제 제목')
    dialog.get_by_label('하위 티켓도 복제').check()
    dialog.get_by_role('button', name='복제', exact=True).click()
    expect(dialog.locator('.request-notice[data-kind=uncertain]')).to_be_visible()
    expect(dialog.get_by_label('새 티켓 제목')).to_be_disabled()
    dialog.get_by_role('button', name='같은 요청으로 다시 확인', exact=True).click()
    expect(dialog).to_have_count(0)
    assert len(requests) == 2 and requests[0] == requests[1]
    assert requests[0]['summary'] == '검토한 복제 제목' and requests[0]['includeChildren']
    assert requests[0]['clientMutationId']
    assert page.evaluate('window.created') == ['DL-5001']


@pytest.mark.parametrize('cascade', [False, True])
def test_header_delete_requires_confirmation_and_explicit_subtask_option(updates_dialog, cascade):
    page, _state, _failed, expect = updates_dialog
    deletes = []
    def delete(route):
        if route.request.method != 'DELETE':
            return route.fallback()
        deletes.append(parse_qs(urlsplit(route.request.url).query))
        route.fulfill(json={'ok': True})
    page.route('**/api/ticket/DL-1?*', delete)
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    page.get_by_role('button', name='티켓 작업', exact=True).click()
    page.get_by_role('menuitem', name='티켓 삭제', exact=True).click()
    dialog = page.locator('.ticket-action-dialog')
    assert deletes == []
    expect(dialog.get_by_label('Sub-task도 함께 삭제')).not_to_be_checked()
    if cascade:
        dialog.get_by_label('Sub-task도 함께 삭제').check()
    dialog.get_by_role('button', name='삭제', exact=True).click()
    expect(dialog).to_have_count(0)
    assert len(deletes) == 1 and deletes[0].get('clientMutationId')
    assert (deletes[0].get('deleteSubtasks') == ['true']) == cascade


def test_context_menu_changes_assignee_using_the_existing_picker(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    assigned = []
    page.route('**/api/ticket/DL-1/menu', lambda route: route.fulfill(json={
        'summary': '대상 티켓', 'mayEdit': True, 'transitions': [], 'childTypes': []}))
    page.route('**/api/mention/users?*', lambda route: route.fulfill(json=[{'id': 'new-owner', 'name': '새 담당자', 'display': '새 담당자'}]))
    def assign(route):
        assigned.append(route.request.post_data_json)
        route.fulfill(json={'ok': True})
    page.route('**/api/ticket/DL-1/assignee', assign)
    page.clock.resume()
    page.evaluate("""async () => {
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {default:TicketMenu}=await import('/components/ui/TicketMenu.js');
      const el=document.createElement('div');document.body.append(el);createApp(TicketMenu).mount(el);
      const ticket=document.createElement('button');ticket.className='tkt';ticket.dataset.key='DL-1';
      ticket.textContent='담당자 변경 대상';document.body.append(ticket);
    }""")
    page.get_by_role('button', name='담당자 변경 대상').click(button='right')
    page.get_by_role('button', name='담당자 변경', exact=True).click()
    with page.expect_response('**/api/ticket/DL-1/assignee') as response:
        page.locator('.up-list button').filter(has_text='새 담당자').click()
    assert response.value.status == 200
    expect(page.locator('.trx.up')).to_have_count(0)
    expect(page.locator('.tkmenu')).to_have_count(0)
    assert assigned == [{'assignee': 'new-owner'}]


def test_late_menu_metadata_does_not_change_another_ticket_clone(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    page.clock.resume()
    page.evaluate("""async () => {
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {api}=await import('/lib/api.js');
      const {default:TicketMenu}=await import('/components/ui/TicketMenu.js');
      window.menuResponses={};api.ticketMenu=key=>new Promise(resolve=>menuResponses[key]=resolve);
      const el=document.createElement('div');document.body.append(el);window.menu=createApp(TicketMenu).mount(el);
      menu.openAt(100,100,'DL-1');menu.openAt(100,100,'DL-2');
      menuResponses['DL-2']({summary:'나중에 선택한 티켓',transitions:[],childTypes:[]});
      menuResponses['DL-1']({summary:'이전 티켓',transitions:[],childTypes:[]});
    }""")
    page.get_by_role('button', name='티켓 복제', exact=True).click()
    expect(page.locator('.ticket-action-dialog').get_by_label('새 티켓 제목')).to_have_value('복제 - 나중에 선택한 티켓')


def test_context_menu_fits_near_the_viewport_bottom(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    page.set_viewport_size({'width': 960, 'height': 720})
    page.clock.resume()
    page.evaluate("""async () => {
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {api}=await import('/lib/api.js');
      const {default:TicketMenu}=await import('/components/ui/TicketMenu.js');
      api.ticketMenu=async()=>({mayEdit:true,transitions:[{id:'1',to:'진행'},{id:'2',to:'완료'}],childTypes:['Sub-task']});
      const el=document.createElement('div');document.body.append(el);window.menu=createApp(TicketMenu).mount(el);
      menu.openAt(950,710,'DL-1');
    }""")
    menu = page.locator('.tkmenu')
    expect(menu.get_by_role('button', name='티켓 삭제', exact=True)).to_be_visible()
    box = menu.bounding_box()
    assert box['y'] + box['height'] <= 712


def test_partial_clone_keeps_identity_after_a_later_definite_rejection(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    requests = []
    def clone(route):
        requests.append(route.request.post_data_json)
        route.fulfill(status=403 if len(requests) == 1 else 400, json={
            'error': '일부 생성 후 권한 오류' if len(requests) == 1 else '다시 확인할 수 없습니다',
            'uncertain': len(requests) == 1})
    page.route('**/api/ticket/DL-1/clone', clone)
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    page.get_by_role('button', name='티켓 작업', exact=True).click()
    page.get_by_role('menuitem', name='티켓 복제', exact=True).click()
    dialog = page.locator('.ticket-action-dialog')
    dialog.get_by_role('button', name='복제', exact=True).click()
    dialog.get_by_role('button', name='같은 요청으로 다시 확인', exact=True).click()
    notice = dialog.locator('.request-notice[data-kind=validation]')
    expect(notice).to_be_visible()
    assert '다시 확인할 수 없습니다' not in notice.inner_text()
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('다시 확인할 수 없습니다')
        page.keyboard.press('Tab')
        assert details.evaluate('el=>el.contains(document.activeElement)')
        page.keyboard.press('Escape')
        expect(details).to_have_count(0)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_label('새 티켓 제목')).to_be_disabled()
    expect(dialog.get_by_role('button', name='같은 요청으로 다시 확인', exact=True)).to_be_visible()
    assert len(requests) == 2 and requests[0] == requests[1]


def test_delete_dialog_contains_keyboard_focus_and_restores_the_opener(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    opener = page.get_by_role('button', name='티켓 작업', exact=True)
    opener.click()
    page.get_by_role('menuitem', name='티켓 삭제', exact=True).click()
    dialog = page.locator('.ticket-action-dialog')
    expect(dialog.get_by_role('button', name='취소', exact=True)).to_be_focused()
    first = dialog.get_by_role('button', name='닫기', exact=True)
    first.focus(); page.keyboard.press('Shift+Tab')
    expect(dialog.get_by_role('button', name='삭제', exact=True)).to_be_focused()
    page.keyboard.press('Tab'); expect(first).to_be_focused()
    page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(page.locator('.tkt-dlg')).to_be_visible()
    expect(opener).to_be_focused()


def test_cascade_delete_evicts_and_notifies_the_cached_child(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    child_reads = []
    def child(route):
        child_reads.append(route.request.url)
        route.fulfill(json={'key': 'DL-2', 'summary': 'cached child'})
    page.route('**/api/ticket/DL-2', child)
    page.route('**/api/ticket/DL-1?*', lambda route: route.fulfill(json={'ok': True, 'deletedKeys': ['DL-1', 'DL-2']}))
    page.clock.resume()
    page.evaluate("""async()=>{const {api}=await import('/lib/api.js'); await api.ticket('DL-2');
      window.deleted=[];window.addEventListener('ticket-changed', e=>{if(e.detail.deleted)deleted.push(e.detail.key);});}""")
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    page.get_by_role('button', name='티켓 작업', exact=True).click()
    page.get_by_role('menuitem', name='티켓 삭제', exact=True).click()
    dialog = page.locator('.ticket-action-dialog')
    dialog.get_by_label('Sub-task도 함께 삭제').check()
    dialog.get_by_role('button', name='삭제', exact=True).click()
    expect(dialog).to_have_count(0)
    page.evaluate("async()=>{const {api}=await import('/lib/api.js'); await api.ticket('DL-2');}")
    assert len(child_reads) == 2
    assert page.evaluate('window.deleted') == ['DL-1', 'DL-2']
