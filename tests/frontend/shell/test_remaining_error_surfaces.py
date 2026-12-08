"""Technical failures are disclosed deliberately without losing working content."""
import json

import pytest

from frontend.shell.test_request_notice_consumers import notice_ui, static_server, mount  # noqa: F401
from support.request_notices import notice_details


def test_error_toast_keeps_raw_title_and_message_in_closed_details(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/ToastStack', '')
    page.evaluate("""() => {
      window.dispatchEvent(new CustomEvent('lake-toast', {detail: {
        kind:'error', title:'RAW_TOAST_TITLE', message:'RAW_TOAST_STACK', context:'파일 다운로드'
      }}));
    }""")
    notice = page.locator('.toast .request-notice')
    expect(notice).to_be_visible()
    expect(notice.locator('.request-notice-title')).to_contain_text('파일 다운로드')
    assert 'RAW_TOAST_' not in page.locator('body').inner_text()
    assert page.evaluate('vm.toasts[0]._t') is None
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('RAW_TOAST_TITLE')
        expect(details.locator('pre')).to_contain_text('RAW_TOAST_STACK')
    page.get_by_role('button', name='닫기', exact=True).click()
    expect(notice).to_have_count(0)


def test_large_comment_failure_can_retry_without_showing_raw_error(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/CommentBody', """
      window.commentReads=0;
      api.commentBody=async()=>{
        commentReads++;
        if(commentReads===1)throw Object.assign(new Error('RAW_COMMENT_STACK'),{status:503});
        return {id:'12',html:'<p>Recovered complete comment</p>',complete:true,updated:1730000000000};
      };
    """, {'ticketKey':'DL-1','comment':{'id':'12','bodyTooLarge':True}})
    notice = page.locator('.tkt-cmt-b .request-notice[data-kind=server]')
    expect(notice).to_be_visible()
    assert 'RAW_COMMENT_STACK' not in page.locator('body').inner_text()
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('RAW_COMMENT_STACK')
    notice.get_by_role('button', name='다시 불러오기', exact=True).click()
    expect(page.get_by_text('Recovered complete comment', exact=True)).to_be_visible()
    expect(notice).to_have_count(0)
    assert page.evaluate('commentReads') == 2


def test_login_failure_preserves_explicit_retry_and_hides_technical_detail(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/LoginOverlay', """
      api.health=async()=>({});
      window.loginWrites=0;
      api.login=async()=>{loginWrites++;throw Object.assign(new Error('RAW_LOGIN_STACK'),{status:503});};
    """, {'ready':False})
    page.evaluate("window.dispatchEvent(new CustomEvent('request-service-login',{detail:{service:'jira'}}))")
    notice = page.locator('.login-notice')
    expect(notice).to_be_visible()
    expect(notice.get_by_role('button', name='다시 시도', exact=True)).to_be_enabled()
    assert 'RAW_LOGIN_STACK' not in page.locator('body').inner_text()
    assert page.evaluate('loginWrites') == 1
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('RAW_LOGIN_STACK')


@pytest.mark.parametrize('ending', [
    [{'type':'final','ok':False,'error':'RAW_FINAL_STACK','reply':'RAW_FINAL_STACK'}],
    [{'type':'error','message':'RAW_FINAL_STACK'}, {'type':'final','ok':True,'reply':''}],
], ids=['failed-final', 'graph-error-before-snapshot'])
def test_ai_failed_final_keeps_streamed_answer_and_failure_notice(notice_ui, ending):
    page, expect = notice_ui
    page.route('**/api/agent/chat/stream', lambda route: route.fulfill(
        content_type='text/event-stream', body=''.join('data: ' + json.dumps(event) + '\n\n'
            for event in [{'type':'start','thread_id':'partial-answer'},
                          {'type':'token','text':'Already collected progress'}, *ending])))
    mount(page, 'views/AgentView', """
      api.prefs=async()=>({agentEnabled:true});api.health=async()=>({});
    """)
    page.evaluate("() => {vm.text='Keep progress';vm.send();}")
    notice = page.locator('.agent-turn.agent .request-notice')
    expect(notice).to_be_visible()
    expect(page.locator('.agent-turn.agent')).to_contain_text('Already collected progress')
    assert 'RAW_FINAL_STACK' not in page.locator('body').inner_text()
    assert page.evaluate('vm.busy') is False
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('RAW_FINAL_STACK')


def test_editor_loader_failure_uses_notice_and_keeps_raw_detail_collapsed(notice_ui):
    page, expect = notice_ui
    page.route('**/vendor/tiptap.bundle.mjs', lambda route: route.fulfill(
        content_type='application/javascript', body='throw new Error("RAW_EDITOR_LOADER_STACK");'))
    mount(page, 'ui/CommentEditor', "api.mentionUsers=async()=>[];", {'ticketKey':'DL-1'})
    notice = page.locator('.cmt-editor .request-notice[data-kind=network]')
    expect(notice).to_be_visible()
    assert 'RAW_EDITOR_LOADER_STACK' not in page.locator('body').inner_text()
    with notice_details(page,notice) as details:
        expect(details).to_contain_text('에디터를 닫고 다시 열어 주세요.')
        expect(details.locator('pre')).to_contain_text('RAW_EDITOR_LOADER_STACK')


def test_partial_approval_toast_keeps_success_counts_without_raw_error(notice_ui):
    page, expect = notice_ui
    calls = []
    def approve(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json={'ok':True, 'reply':'Partial result', 'result':{
            'created':[{'key':'DL-2'}], 'failed':[{'error':'RAW_APPROVAL_FAILURE'}]}})
    page.route('**/api/agent/approve', approve)
    mount(page, 'views/AgentView', "api.prefs=async()=>({agentEnabled:true});api.health=async()=>({});")
    page.evaluate("""async () => {
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {default:ToastStack}=await import('/components/ui/ToastStack.js');
      const host=document.createElement('div');document.body.append(host);createApp(ToastStack).mount(host);
      vm.turns=[{who:'agent',text:'Approval',pending:{token:'approved-once',items:[]}}];
      await vm.approve();
    }""")
    notice = page.locator('.toast .request-notice[data-kind=partial]')
    expect(notice).to_be_visible()
    expect(notice).to_contain_text('1건 반영했습니다 · 실패 1건')
    assert 'RAW_APPROVAL_FAILURE' not in page.locator('body').inner_text()
    assert len(calls) == 1
    assert calls[0]['token'] == 'approved-once'
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('RAW_APPROVAL_FAILURE')
