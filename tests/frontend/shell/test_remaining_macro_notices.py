"""Remote diagnostics remain in closed details while macro inputs and content remain usable."""
from frontend.shell.test_request_notice_consumers import notice_ui, static_server, mount  # noqa: F401
from support.request_notices import notice_details


def test_macro_search_error_hides_raw_diagnostics_until_details_are_open(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/ConfluenceMacroDialog', """
      api.confluenceSearch=async()=>{throw Object.assign(new Error('RAW_MACRO_FORBIDDEN'),{status:403});};
    """, {'initial':{'name':'include','config':{'params':{}}}})
    page.get_by_placeholder('문서 제목 검색').fill('보존할 검색어')
    notice = page.locator('.request-notice[data-kind=permission]')
    expect(notice).to_be_visible()
    expect(page.get_by_placeholder('문서 제목 검색')).to_have_value('보존할 검색어')
    assert 'RAW_MACRO_FORBIDDEN' not in page.locator('body').inner_text()
    expect(notice.get_by_role('button', name='Confluence 로그인')).to_have_count(0)
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('RAW_MACRO_FORBIDDEN')


def test_macro_child_failure_keeps_known_tree_and_retries_only_failed_branch(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/ConfluenceMacroTree', """
      window.branches=[];window.childFails=true;
      api.confluencePages=async(_space,parent)=>{
        branches.push(parent);
        if(parent==='13' && childFails)throw Object.assign(new Error('RAW_CHILD_UNAVAILABLE'),{status:503});
        return {results:parent==='12'?[{id:'13',title:'Known page'}]:[{id:'14',title:'Recovered child'}],_links:{}};
      };
    """, {'descriptor':{'name':'children','pageId':'12','space':'S','params':{}}})
    page.get_by_role('button', name='Known page 하위 문서').click()
    notice = page.locator('.request-notice[data-kind=server]')
    expect(notice).to_be_visible()
    expect(page.get_by_role('link',name='Known page',exact=True)).to_be_visible()
    assert 'RAW_CHILD_UNAVAILABLE' not in page.locator('body').inner_text()
    page.evaluate('childFails=false')
    notice.get_by_role('button', name='다시 불러오기',exact=True).click()
    expect(page.get_by_role('link',name='Recovered child',exact=True)).to_be_visible()
    assert page.evaluate('branches') == ['12','13','13']


def test_macro_root_retry_keeps_configured_initial_expansion_depth(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/ConfluenceMacroTree', """
      window.branches=[];window.rootFails=true;
      api.confluencePages=async(_space,parent)=>{
        branches.push(parent);
        if(parent==='12' && rootFails)throw Object.assign(new Error('RAW_ROOT_UNAVAILABLE'),{status:503});
        return {results:parent==='12'?[{id:'13',title:'Parent page'}]:[{id:'14',title:'Initially expanded child'}],_links:{}};
      };
    """, {'descriptor':{'name':'children','pageId':'12','space':'S','params':{'depth':'2'}}})
    notice = page.locator('.request-notice[data-kind=server]')
    expect(notice).to_be_visible()
    page.evaluate('rootFails=false')
    notice.get_by_role('button', name='다시 불러오기', exact=True).click()
    expect(page.get_by_role('link', name='Initially expanded child', exact=True)).to_be_visible()
    assert page.evaluate('branches') == ['12','12','13']
