"""Failed active searches resume; abandoned queries never retry after authentication."""
from urllib.parse import parse_qs, urlsplit

import pytest

from frontend.shell.test_request_notice_consumers import notice_ui, static_server  # noqa: F401
from frontend.shell.test_compact_request_notice import mount_owned


def test_visible_search_retries_only_failed_source_after_auth_returns(notice_ui):
    page, expect = notice_ui
    mount_owned(page, 'ui/SearchOverlay', '''
      window.searchReady=false;window.searchReads=[];
      api.recent=async()=>[];
      api.search=async(q,scope,only)=>{
        searchReads.push(only);
        return only==='jira'?{jira:searchReady?{items:[{key:'DL-1',title:'복구된 티켓'}]}:
          {error:'Jira 인증 만료',needLogin:true}}:
          only==='confluence'?{confluence:{items:[{title:'보존할 문서',url:'/wiki/1',path:[]}]}}:
          {bitbucket:{items:[]}};
      };
    ''', {})
    page.locator('.sr-input').fill('DL-1')
    expect(page.locator('.request-notice[data-kind=auth]')).to_be_visible()
    expect(page.get_by_text('보존할 문서', exact=True)).to_be_visible()
    page.evaluate("searchReady=true;window.dispatchEvent(new CustomEvent('auth-ok'))")
    expect(page.get_by_text('복구된 티켓', exact=True)).to_be_visible()
    expect(page.get_by_text('보존할 문서', exact=True)).to_be_visible()
    expect(page.locator('.sr-input')).to_have_value('DL-1')
    expect(page.locator('.request-notice[data-kind=auth]')).to_have_count(0)
    assert page.evaluate('searchReads') == ['jira', 'confluence', 'bitbucket', 'jira']
    # A deactivated KeepAlive search must not start hidden recovery reads.
    page.evaluate("childVm.res.jira.error=Object.assign(new Error('expired again'),{needLogin:true})")
    expect(page.locator('.request-notice[data-kind=auth]')).to_be_visible()
    page.evaluate('ownedState.closed=true')
    expect(page.locator('.sr-input')).to_have_count(0)
    page.evaluate("window.dispatchEvent(new CustomEvent('auth-ok'))")
    page.wait_for_timeout(350)  # Beyond the actual typeahead debounce: leaked listeners would issue a read.
    assert page.evaluate('searchReads.length') == 4


@pytest.mark.parametrize('action', ['close', 'replace-query'])
def test_abandoned_pending_search_does_not_retry_after_auth(notice_ui, action):
    page, expect = notice_ui
    reads, probes = [], []
    ready = [False]
    def search(route):
        query = parse_qs(urlsplit(route.request.url).query)
        source, text = query['only'][0], query['q'][0]
        reads.append((source, text))
        value = {'items': []}
        if source == 'jira':
            value = {'items': [{'key': text, 'title': '복구된 ' + text}]} if ready[0] else {
                'items': [], 'error': 'session expired', 'needLogin': True}
        elif source == 'confluence':
            value = {'items': [{'title': '보존된 ' + text, 'url': '/wiki/1', 'path': []}]}
        route.fulfill(json={source: value})
    page.route('**/api/search?*', search)
    page.route('**/api/auth/probe?recover=1', lambda route: probes.append(route))
    page.evaluate("window.authCount=0;window.addEventListener('auth-ok',()=>authCount++)")
    mount_owned(page, 'ui/SearchOverlay', 'api.recent=async()=>[];', {})
    with page.expect_request('**/api/auth/probe?recover=1'):
        page.locator('.sr-input').fill('DL-1')
    expect(page.get_by_text('보존된 DL-1', exact=True)).to_be_visible()
    if action == 'close':
        page.evaluate('ownedState.closed=true')
        expect(page.locator('.sr-input')).to_have_count(0)
    else:
        page.locator('.sr-input').fill('DL-2')
        expect(page.get_by_text('보존된 DL-2', exact=True)).to_be_visible()
    ready[0] = True
    assert len(probes) == 1
    probes[0].fulfill(json={'ok': True, 'recovered': True})
    page.wait_for_function('authCount===1')
    if action == 'replace-query':
        expect(page.get_by_text('복구된 DL-2', exact=True)).to_be_visible()
    page.wait_for_timeout(350)
    assert reads.count(('jira', 'DL-1')) == 1
    assert reads.count(('confluence', 'DL-1')) == 1
