"""Compact notices keep the page usable and disclose diagnostics only by request."""
import pytest

from frontend.shell.test_request_notice_consumers import notice_ui, static_server, mount  # noqa: F401
from support.request_notices import notice_details


def mount_owned(page,component,setup,props):
    page.evaluate('''async ({component,setup,props})=>{
      const {createApp,h,KeepAlive,reactive}=await import('/vendor/vue.esm-browser.prod.js');
      const {api}=await import('/lib/api.js');
      const {default:Component}=await import('/components/'+component+'.js');
      await new Function('api',setup)(api);
      window.ownedState=reactive({closed:false,opened:[]});
      createApp({setup(){return()=>h(KeepAlive,null,{default:()=>ownedState.closed?null:h(Component,{
        ...props,ref:vm=>{window.childVm=vm;},onClose:()=>{ownedState.closed=true;},
        onOpenTicket:key=>ownedState.opened.push(key)
      })});}}).mount('#app');
    }''',{'component':component,'setup':setup,'props':props})


@pytest.mark.parametrize('width,max_height', [(190,64),(560,36)], ids=['narrow-sidebar','wide-form'])
def test_compact_notice_opens_separate_details_and_restores_focus(notice_ui, width, max_height):
    page, expect = notice_ui
    mount(page, 'ui/RequestNotice', '', {'error':{'status':503,'message':'RAW_COMPACT_TRACE'},'context':'히스토리'})
    page.locator('#app').evaluate('(el,width)=>{el.style.width=width+"px";el.style.padding="0";}',width)
    notice=page.locator('.request-notice')
    expect(notice).to_be_visible()
    assert notice.bounding_box()['height'] <= max_height
    assert page.locator('body').evaluate('(el)=>el.scrollWidth<=innerWidth')
    assert 'RAW_COMPACT_TRACE' not in page.locator('body').inner_text()
    summary=notice.locator('.request-notice-title')
    assert summary.evaluate('el=>getComputedStyle(el).color') == page.evaluate(
        '()=>{const el=document.createElement("span");el.style.color="var(--danger)";document.body.append(el);const color=getComputedStyle(el).color;el.remove();return color;}')
    trigger=notice.get_by_role('button',name='상세 보기',exact=True)
    trigger.click()
    dialog=page.get_by_role('dialog',name='오류 상세',exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.locator('pre')).to_contain_text('RAW_COMPACT_TRACE')
    assert notice.bounding_box()['height'] <= max_height
    assert 'RAW_COMPACT_TRACE' not in notice.inner_text()
    page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(trigger).to_be_focused()
    trigger.click()
    dialog.get_by_role('button',name='닫기',exact=True).click()
    expect(dialog).to_have_count(0)


def test_transition_details_escape_does_not_close_the_underlying_draft(notice_ui):
    page, expect = notice_ui
    mount_owned(page,'ui/TransitionDialog','api.timetracking=async()=>({});api.mentionUsers=async()=>[];',
                {'ticket':'DL-1','transition':{'id':'11','name':'진행','fields':{}}})
    page.wait_for_function('()=>!!window.childVm?._guardEscape')
    page.evaluate("childVm.err=Object.assign(new Error('TRANSITION_DETAIL_TRACE'),{status:503})")
    notice=page.locator('.request-notice[data-kind=server]')
    with notice_details(page,notice) as details:
        page.keyboard.press('Escape')
        expect(details).to_have_count(0)
    assert page.evaluate('ownedState.closed') is False
    expect(notice).to_be_visible()


def test_search_details_owns_enter_and_arrow_keys(notice_ui):
    page, expect = notice_ui
    mount_owned(page,'ui/SearchOverlay',"""
      api.recent=async()=>[];
      api.search=async(_q,_scope,only)=>only==='jira'
        ?{jira:{items:[{key:'DL-1',title:'Retained search result'}]}}
        :only==='confluence'?{confluence:{error:'SEARCH_DETAIL_TRACE',status:403}}:{bitbucket:{items:[]}};
    """,{})
    page.evaluate("childVm.q='DL-1'")
    notice=page.locator('.sr-box > .dialog-notices .request-notice[data-kind=permission]')
    with notice_details(page,notice) as details:
        active=page.evaluate('childVm.active')
        page.keyboard.press('ArrowDown')
        assert page.evaluate('childVm.active') == active
        page.keyboard.press('Enter')
        expect(details).to_have_count(0)
    assert page.evaluate('ownedState.closed') is False
    assert page.evaluate('ownedState.opened') == []


def settings_failure(page):
    mount(page,'ui/SettingsMenu',"""
      window.probeCount=0;api.prefs=async()=>({});api.health=async()=>({});api.cached=()=>null;
      api.raw=async path=>path==='/api/dev/sso/Confluence'
        ?{configured:true,authenticated:false,status:401,detail:'SETTINGS_TRACE_'+(++probeCount)}:{configured:false};
    """)
    page.get_by_role('button',name='설정',exact=True).click()
    return page.locator('.setmenu-panel .request-notice[data-kind=auth]')


def test_settings_details_remains_open_when_selecting_or_copying_diagnostics(notice_ui):
    page, expect = notice_ui
    notice=settings_failure(page)
    page.evaluate("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async text=>{window.copiedDetails=text;}}})")
    with notice_details(page,notice) as details:
        details.locator('pre').click()
        expect(details).to_be_visible()
        details.get_by_role('button',name='상세 정보 복사',exact=True).click()
        expect(details.get_by_role('status')).to_have_text('상세 정보를 복사했습니다.')
        assert 'SETTINGS_TRACE_' in page.evaluate('copiedDetails')
        expect(page.locator('.setmenu-panel')).to_be_visible()


def test_settings_details_keeps_the_opened_snapshot_during_background_probes(notice_ui):
    page, expect = notice_ui
    notice=settings_failure(page)
    with notice_details(page,notice) as details:
        before=details.locator('pre').inner_text()
        page.evaluate('vm.probeAll()')
        page.wait_for_function('()=>probeCount>=2')
        expect(details).to_be_visible()
        expect(details.locator('pre')).to_have_text(before)
