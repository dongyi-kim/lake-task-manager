"""Long comments are read and edited inside the actual dialog, without external fallback."""
import os
from pathlib import Path
import pytest

from frontend.ticket_dialog.test_ticket_updates_ui import updates_dialog, static_server  # noqa: F401


@pytest.mark.parametrize('deferred', [False, True], ids=['received-body', 'deferred-body'])
def test_long_comment_renders_its_last_line_and_opens_full_editor(updates_dialog, deferred):
    page, state, failed, expect = updates_dialog
    state.update(seen=state['now'] - 86400000, latest=0, comment_at=0)
    html = '<p>' + '긴 댓글 한글 ' * 25000 + '</p><p><strong>댓글 마지막 문장</strong></p>'
    state['comments'] = [{'id': '77', 'author': '작성자', 'date': state['iso'](state['now']), 'html': '' if deferred else html,
                          **({'bodyTooLarge': True} if deferred else {})}]
    state['comments_complete'] = not deferred
    state['comments_total'] = 1
    reads = []
    def full_body(route):
        reads.append(route.request.url)
        route.fulfill(json={'id': '77', 'html': html})
    page.route('**/api/issue/DL-1/comments/77?*', full_body)
    page.route('**/api/ticket/DL-1/comment/77/source', lambda route: route.fulfill(json={'id': '77', 'html': html}))
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    comment = page.locator('.tkt-comments .tkt-cmt')
    expect(comment).to_have_count(1)
    expect(comment.get_by_role('link', name='Jira에서 댓글 보기 · 수정')).to_have_count(0)
    comment.scroll_into_view_if_needed()
    expect(comment.get_by_text('댓글 마지막 문장', exact=True)).to_be_visible()
    assert comment.locator('.tkt-cmt-b').text_content().count('긴 댓글 한글') == 25000
    expect(comment.get_by_role('link', name='Jira에서 댓글 보기 · 수정')).to_have_count(0)
    assert len(reads) == int(deferred)
    comment.get_by_role('button', name='수정', exact=True).click()
    editor = comment.locator('.ProseMirror')
    expect(editor).to_be_visible()
    assert '댓글 마지막 문장' in editor.inner_text()
    assert editor.text_content().count('긴 댓글 한글') == 25000
    if target := os.environ.get('LTM_UI_EVIDENCE_DIR'):
        editor.locator('p').last.scroll_into_view_if_needed()
        page.screenshot(path=str(Path(target) / f'long-comment-editor-{deferred}.png'))
    assert not failed


def test_deferred_body_failure_is_local_and_a_late_response_cannot_replace_a_new_page(updates_dialog):
    page, state, failed, expect = updates_dialog
    state.update(seen=state['now'], latest=0, comment_at=0, comments_complete=False, comments_total=1)
    state['comments'] = [{'id': '77', 'author': '작성자', 'html': '', 'bodyTooLarge': True}]
    held, mode = [], ['fail']
    def body(route):
        if mode[0] == 'fail':
            route.fulfill(status=503, json={'detail': '댓글 연결 지연'})
        else:
            held.append(route)
    page.route('**/api/issue/DL-1/comments/77?*', body)
    page.expose_function('pendingBodyResponses', lambda: len(held))
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    comment = page.locator('.tkt-comments .tkt-cmt')
    expect(comment.get_by_text('댓글 연결 지연', exact=True)).to_be_visible()
    expect(comment.get_by_role('button', name='수정', exact=True)).to_be_enabled()
    mode[0] = 'hold'
    comment.get_by_role('button', name='다시 불러오기', exact=True).click()
    page.wait_for_function('async()=>await pendingBodyResponses()===1')
    assert held
    page.evaluate("() => window.harness.$refs.ticket.applyUpdateComments([{id:'new',html:'<p>현재 페이지 댓글</p>'}], '', {total:1,complete:true})")
    expect(page.get_by_text('현재 페이지 댓글', exact=True)).to_be_visible()
    held[0].fulfill(json={'id': '77', 'html': '<p>이전 페이지 댓글</p>'})
    expect(page.get_by_text('이전 페이지 댓글', exact=True)).to_have_count(0)
    assert failed == [(503, '/api/issue/DL-1/comments/77')]


def test_offscreen_long_bodies_release_dom_and_reuse_the_bounded_cache(updates_dialog):
    page, state, _failed, expect = updates_dialog
    state.update(seen=state['now'], latest=0, comment_at=0, comments_complete=False, comments_total=2)
    state['comments'] = [{'id': '77', 'author': '작성자', 'html': '', 'bodyTooLarge': True},
                         {'id': '78', 'author': '다음 작성자', 'html': '<p>다음 댓글</p>' * 100 + '<p>다음 댓글 위치</p>'}]
    calls = []
    html = '<p>' + '긴 본문 내용 ' * 25000 + '</p><p>긴 본문 끝</p>'
    def body(route):
        calls.append(route.request.url)
        route.fulfill(json={'id': '77', 'html': html})
    page.route('**/api/issue/DL-1/comments/77?*', body)
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    long_body = page.locator('.tkt-cmt-b').first
    expect(long_body.get_by_text('긴 본문 끝', exact=True)).to_be_visible()
    page.get_by_text('다음 댓글 위치', exact=True).scroll_into_view_if_needed()
    expect(long_body.get_by_text('긴 본문 끝', exact=True)).to_have_count(0)
    long_body.scroll_into_view_if_needed()
    expect(long_body.get_by_text('긴 본문 끝', exact=True)).to_be_visible()
    assert len(calls) == 1


@pytest.mark.parametrize('kind', ['read-long', 'unread-long', 'edited-unread', 'unknown-read-state', 'read-short',
                                 'read-long-deferred', 'edited-deferred', 'unknown-deferred-version'])
def test_only_long_previously_read_comments_start_folded(updates_dialog, kind):
    page, state, _failed, expect = updates_dialog
    now, day = state['now'], 86400000
    state.update(seen=None if kind == 'unknown-read-state' else now - day,
                 latest=0, comment_at=0, comments_complete=True, comments_total=1)
    html = '<p>짧은 댓글</p>' if kind == 'read-short' else '<p>' + '댓글 내용<br>' * 100 + '</p><p>펼친 댓글의 마지막 줄</p>'
    row = {'id': '77', 'author': '작성자', 'html': html,
           'date': state['iso'](now if kind == 'unread-long' else now - 2 * day)}
    if kind == 'edited-unread':
        row['updated'] = state['iso'](now)
    if kind in ['read-long-deferred', 'edited-deferred', 'unknown-deferred-version']:
        row.update(html='', bodyTooLarge=True)
        def body(route):
            version = {} if kind == 'unknown-deferred-version' else {
                'date': row['date'], 'updated': state['iso'](now if kind == 'edited-deferred' else now - 2 * day)}
            route.fulfill(json={'id': '77', 'html': html, **version})
        page.route('**/api/issue/DL-1/comments/77?*', body)
    state['comments'] = [row]
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    comment = page.locator('.tkt-comments .tkt-cmt')
    expect(comment).to_have_count(1)
    more = comment.get_by_role('button', name='더보기', exact=True)
    if kind in ['read-long', 'read-long-deferred']:
        expect(more).to_be_visible()
        expect(more).to_have_attribute('aria-expanded', 'false')
        heights = comment.locator('.cmt-body-html').evaluate('(el)=>[el.clientHeight,el.scrollHeight]')
        assert heights[0] < heights[1]
        more.click()
        less = comment.get_by_role('button', name='접기', exact=True)
        expect(less).to_have_attribute('aria-expanded', 'true')
        expect(comment.get_by_text('펼친 댓글의 마지막 줄', exact=True)).to_be_visible()
        less.click()
        expect(more).to_be_visible()
    else:
        expect(comment.get_by_text('짧은 댓글' if kind == 'read-short' else '펼친 댓글의 마지막 줄', exact=True)).to_be_visible()
        page.wait_for_function('() => window.harness.$refs.ticket.updatesReady')
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        expect(more).to_have_count(0)
        assert 'folded' not in comment.locator('.cmt-body-html').get_attribute('class')


def test_rendered_complete_deferred_thread_becomes_read_without_folding_the_current_view(updates_dialog):
    page, state, _failed, expect = updates_dialog
    date = state['iso'](state['latest'])
    state.update(comments_total=1, comments_complete=False)
    state['comments'] = [{'id': '77', 'author': '작성자', 'html': '', 'date': date, 'bodyTooLarge': True}]
    html = '<p>' + '새 긴 댓글<br>' * 100 + '</p><p>전부 읽은 마지막 줄</p>'
    reads = []
    def body(route):
        assert state['acks'] == []
        reads.append(route.request.url)
        route.fulfill(json={'id': '77', 'html': html, 'date': date, 'updated': date,
                            'complete': True, 'fetchedAt': state['now'] / 1000})
    page.route('**/api/issue/DL-1/comments/77?*', body)
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    comment = page.locator('.tkt-comments .tkt-cmt')
    expect(comment.get_by_text('전부 읽은 마지막 줄', exact=True)).to_be_visible()
    page.wait_for_function('() => window.harness.$refs.ticket._updateAckThrough > 0', timeout=5000)
    assert len(reads) == len(state['acks']) == 1
    expect(comment.get_by_role('button', name='더보기', exact=True)).to_have_count(0)
    page.keyboard.press('Escape')
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    expect(page.locator('.tkt-cmt').get_by_role('button', name='더보기', exact=True)).to_be_visible()
