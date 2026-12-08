"""Popup actions remain reachable at viewport edges and with long transition comments."""
import os
from pathlib import Path

import pytest

from frontend.shell.test_request_notice_consumers import notice_ui, static_server, mount  # noqa: F401


@pytest.fixture
def popup_ui(notice_ui, static_server):
    page, expect = notice_ui
    page.add_style_tag(url=static_server + '/styles/ticket.css')
    return page, expect


def _capture(page, name):
    if directory := os.environ.get('LTM_UI_EVIDENCE_DIR'):
        page.screenshot(path=str(Path(directory) / name))


def _assert_within_viewport(locator, page):
    # API rendering, ResizeObserver and Vue's position update settle on separate microtasks.
    page.wait_for_function('''el => {
      const r = el.getBoundingClientRect();
      return r.left >= 7 && r.top >= 7 && r.right <= innerWidth-7 && r.bottom <= innerHeight-7;
    }''', arg=locator.element_handle(), timeout=3000)
    box = locator.bounding_box()
    size = page.viewport_size
    assert box and box['x'] >= 7 and box['y'] >= 7, box
    assert box['x'] + box['width'] <= size['width'] - 7, box
    assert box['y'] + box['height'] <= size['height'] - 7, box


def _open_menu(page, expect):
    mount(page, 'ui/TicketMenu', '''
      api.ticketMenu = () => new Promise(resolve => { window.resolveMenu = resolve; });
      window.copiedLinks = [];
      Object.defineProperty(navigator, 'clipboard', {configurable:true,
        value:{writeText:async value => copiedLinks.push(value)}});
    ''')
    page.evaluate('''() => {
      const ticket = document.createElement('button');
      ticket.className = 'tkt'; ticket.dataset.key = 'DL-1'; ticket.textContent = '우클릭 티켓';
      ticket.style.cssText = 'position:fixed;right:2px;bottom:2px;';
      document.body.append(ticket);
    }''')
    page.get_by_role('button', name='우클릭 티켓', exact=True).click(button='right')
    expect(page.locator('.tkm-loading')).to_be_visible()


@pytest.mark.parametrize('width', [1280, 390], ids=['desktop', 'narrow'])
def test_context_menu_fits_long_async_metadata_and_scrolls_to_last_action(popup_ui, width):
    page, expect = popup_ui
    page.set_viewport_size({'width': width, 'height': 600})
    _open_menu(page, expect)
    _assert_within_viewport(page.locator('.tkmenu'), page)
    page.evaluate('''() => resolveMenu({mayEdit:true,status:'진행 중',assigneeId:'one',
      assignee:'담당자_' + 'LongUnbrokenName'.repeat(25),me:{id:'me'},childTypes:['Sub-task'],
      jiraBase:'https://jira.example',transitions:Array.from({length:24},(_,i)=>({
        id:String(i),to:'상태_' + 'LongUnbrokenWorkflowName'.repeat(15),toCategory:'inprogress'}))})''')
    expect(page.locator('.tkm-loading')).to_have_count(0)
    menu = page.locator('.tkmenu')
    _assert_within_viewport(menu, page)
    assert menu.evaluate('el => el.scrollHeight > el.clientHeight')
    assert menu.evaluate('el => el.scrollWidth <= el.clientWidth + 1')
    last = menu.get_by_role('button', name='Jira 링크 복사', exact=False)
    last.scroll_into_view_if_needed()
    _capture(page, f'popup-menu-{width}.png')
    last.click()
    assert page.evaluate('copiedLinks') == ['https://jira.example/browse/DL-1']


def test_open_context_menu_refits_when_window_shrinks(popup_ui):
    page, expect = popup_ui
    _open_menu(page, expect)
    page.evaluate("() => resolveMenu({mayEdit:true,transitions:[],childTypes:[]})")
    expect(page.locator('.tkm-loading')).to_have_count(0)
    page.set_viewport_size({'width': 600, 'height': 360})
    page.wait_for_function('''() => {
      const r = document.querySelector('.tkmenu').getBoundingClientRect();
      return r.left >= 7 && r.top >= 7 && r.right <= innerWidth-7 && r.bottom <= innerHeight-7;
    }''')
    _assert_within_viewport(page.locator('.tkmenu'), page)
    page.locator('.tkmenu').get_by_role('button', name='티켓 복제', exact=True).click()
    expect(page.locator('.ticket-action-dialog')).to_be_visible()


@pytest.mark.parametrize('width', [1280, 390], ids=['desktop', 'narrow'])
def test_long_transition_comment_keeps_footer_visible_and_submits_full_text(popup_ui, width):
    page, expect = popup_ui
    page.set_viewport_size({'width': width, 'height': 480})
    mount(page, 'ui/TransitionDialog', '''
      api.timetracking = async () => ({hoursPerDay:8});
      api.ticketBadge = async () => ({assigneeId:'me',assignee:'담당자'});
      api.mentionUsers = async () => [];
      window.transitionsSent = [];
      api.doTransition = async (key,payload) => { transitionsSent.push({key,payload}); return {ok:true}; };
    ''', {'ticket':'DL-1','transition':{'id':'31','name':'완료','to':'완료','toCategory':'done',
         'fields':[{'id':'worklog','required':True},{'id':'assignee','required':True},
                   {'id':'resolution','required':True,'allowedValues':[{'id':'1','name':'Done'}]},
                   {'id':'comment','required':True}]}})
    editor = page.locator('.trx .ProseMirror')
    expect(editor).to_be_visible()
    text = '\n'.join(f'진행 보고 {i}: 처리 내용과 검증 결과를 남깁니다.' for i in range(100))
    editor.fill(text)
    page.locator('.trx-time input').nth(1).fill('2')
    expect(page.locator('.trx-chip')).to_be_visible()
    footer = page.locator('.trx-f2')
    _assert_within_viewport(footer, page)
    assert page.locator('.trx-b').evaluate('el => el.scrollHeight > el.clientHeight')
    # Scrolling either way must leave the actions outside the scrollable body.
    for end in [0, 100000]:
        page.locator('.trx-b').evaluate('(el,end) => { el.scrollTop=end; }', end)
        _assert_within_viewport(footer, page)
    _capture(page, f'popup-transition-{width}.png')
    page.locator('.trx-ok').click()
    page.wait_for_function('transitionsSent.length === 1')
    sent = page.evaluate('transitionsSent[0]')
    assert sent['key'] == 'DL-1' and sent['payload']['id'] == '31'
    assert '진행 보고 0:' in sent['payload']['commentHtml']
    assert '진행 보고 99:' in sent['payload']['commentHtml']
    assert sent['payload']['hours'] == 2
