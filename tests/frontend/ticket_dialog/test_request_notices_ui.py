"""Rendered failures retain independent ticket panels and never replay an uncertain write."""
from frontend.ticket_dialog.test_ticket_updates_ui import updates_dialog, static_server  # noqa: F401
from support.request_notices import notice_details

def _diagnostics(page):
    page.on('pageerror', lambda error: print('PAGE ERROR:', error))
    page.on('console', lambda message: print('CONSOLE:', message.text) if message.type == 'error' else None)


def test_forbidden_comments_offer_details_without_login_or_hiding_ticket(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    _diagnostics(page)
    page.route('**/api/issue/DL-1/comments**', lambda route: route.fulfill(status=403,
        json={'error': 'comment access forbidden', 'needLogin': True}))
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    notice = page.locator('.request-notice[data-kind=permission]')
    expect(notice).to_be_visible()
    expect(notice.get_by_role('button', name='Jira 로그인')).to_have_count(0)
    expect(page.get_by_text('읽을 본문', exact=True)).to_be_visible()
    with notice_details(page,notice) as details:
        expect(details.locator('pre')).to_contain_text('comment access forbidden')


def test_failed_history_retries_only_history_and_keeps_title_editable(updates_dialog):
    page, state, _failed, expect = updates_dialog
    history_calls = []
    def timeline(route):
        history_calls.append(route.request.url)
        route.fulfill(status=503, json={'error': 'history slow'}) if len(history_calls) == 1 else route.fulfill(json=[])
    page.route('**/api/ticket/DL-1/timeline?*', timeline)
    page.route('**/api/ticket/DL-1/editmeta', lambda route: route.fulfill(json={'summary': {'required': True}}))
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    notice = page.locator('.request-notice[data-kind=server]')
    expect(notice).to_be_visible()
    page.get_by_role('button', name='제목 수정', exact=True).click()
    page.locator('.tb-sum-input').fill('히스토리와 독립된 편집')
    notice.get_by_role('button', name='다시 불러오기', exact=True).click()
    expect(notice).to_have_count(0)
    expect(page.locator('.tb-sum-input')).to_have_value('히스토리와 독립된 편집')
    assert len(history_calls) == 2


def test_uncertain_title_write_preserves_input_without_automatic_retry(updates_dialog):
    page, _state, _failed, expect = updates_dialog
    writes = []
    page.route('**/api/ticket/DL-1/editmeta', lambda route: route.fulfill(json={'summary': {'required': True}}))
    def save(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=503, json={'error': 'write response lost', 'uncertain': True})
    page.route('**/api/ticket/DL-1/fields', save)
    page.clock.resume()
    page.get_by_role('button', name='티켓 열기', exact=True).click()
    page.get_by_role('button', name='제목 수정', exact=True).click()
    page.locator('.tb-sum-input').fill('유지해야 하는 제목')
    page.locator('.tb-sum-input').press('Enter')
    notice = page.locator('.request-notice[data-kind=uncertain]')
    expect(notice).to_be_visible()
    expect(notice.get_by_role('button', name='다시 불러오기')).to_have_count(0)
    expect(page.locator('.tb-sum-input')).to_have_value('유지해야 하는 제목')
    expect(page.get_by_text('읽을 본문', exact=True)).to_be_visible()
    assert len(writes) == 1

