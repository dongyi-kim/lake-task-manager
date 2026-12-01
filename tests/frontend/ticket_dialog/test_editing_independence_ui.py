"""Fresh description gates editing independently from history; open drafts stay intact."""
import os
from pathlib import Path
from frontend.ticket_dialog.test_ticket_updates_ui import updates_dialog, static_server  # noqa: F401


def test_held_history_keeps_description_title_and_field_edits_independent(updates_dialog, tmp_path):
    page, state, failed, expect = updates_dialog
    history, detail, saved = [], [], []
    hold_detail = [False]
    hold_history = [True]

    def timeline(route):
        if hold_history[0]:
            history.append(route)
        else:
            route.fulfill(json=state['timeline'])

    def ticket(route):
        if hold_detail[0]:
            detail.append(route)
        else:
            route.fulfill(json=state['detail'])

    def save_fields(route):
        body = route.request.post_data_json
        saved.append(body)
        state['detail'].update(body)
        if 'duedate' in body:
            state['detail']['due'] = body['duedate']
        route.fulfill(json={'ok': True})

    page.route('**/api/ticket/DL-1/timeline?*', timeline)
    page.route('**/api/ticket/DL-1/editmeta', lambda route: route.fulfill(json={
        'summary': {'name': 'Summary'}, 'description': {'name': 'Description'},
        'duedate': {'name': 'Due date'}}))
    page.route('**/api/ticket/DL-1/fields', save_fields)
    page.route('**/api/ticket/DL-1', ticket)
    page.route('**/api/ticket/DL-1?*', ticket)
    with page.expect_request('**/api/ticket/DL-1/timeline?*'):
        page.locator('#app > button').click()
    page.wait_for_function('harness.$refs.ticket.v && harness.$refs.ticket.emeta?.description')
    page.wait_for_function('harness.$refs.ticket.timelineLoading')
    assert history
    hold_detail[0] = True
    with page.expect_request('**/api/ticket/DL-1?*'):
        page.locator('.sec-edit').first.click()
    editor = page.locator('.tkt-desc-edit .ProseMirror')
    expect(page.locator('.tkt-desc-preparing')).to_be_visible()
    expect(editor).to_have_count(0)
    assert page.evaluate('harness.$refs.ticket.descPreparing && !harness.$refs.ticket.descEdit')
    assert detail, 'only the editor preparation waits for the fresh description'
    assert history, 'history remains pending throughout description preparation'
    state['detail'].update(descriptionHtml='<p>fresh baseline from Jira</p>',
                           descriptionEditHtml='<p>fresh editable source from Jira</p>')
    detail.pop(0).fulfill(json=state['detail'])
    expect(editor).to_be_visible()
    expect(editor).to_have_text('fresh editable source from Jira')
    expect(page.locator('.tkt-desc-preparing')).to_have_count(0)
    assert page.evaluate('harness.$refs.ticket.timelineLoading')
    assert history, 'the editor opens without completing history'
    editor.fill('unsaved draft survives history and detail')
    page.wait_for_function('harness.$refs.ticket.descEdit')
    expect(page.locator('.tkt-desc-edit')).to_be_visible()

    # Title and field saves proceed while history and their background readbacks wait.
    page.get_by_role('button', name='제목 수정', exact=True).click()
    page.locator('.tb-sum-input').fill('Updated while history waits')
    page.locator('.tb-sum-input').press('Enter')
    expect(page.locator('.tb-sum')).to_have_text('Updated while history waits')
    page.wait_for_function('!harness.$refs.ticket.sumBusy')
    assert saved == [{'summary': 'Updated while history waits'}]
    expect(editor).to_have_text('unsaved draft survives history and detail')

    # Saving an ordinary field is independent as well; the readback may remain queued.
    page.locator('.fe-v[title="작업 기한 수정"]').click()
    page.locator('.fe-date-t').fill('2026-12-15')
    page.locator('.fe-date-t').press('Enter')
    page.wait_for_function('document.querySelectorAll(".fe-date-t").length===0')
    assert saved[-1] == {'duedate': '2026-12-15'}
    expect(editor).to_have_text('unsaved draft survives history and detail')

    # Late refreshes can report conflicts, but cannot supply a new editor initial value.
    hold_detail[0] = False
    hold_history[0] = False
    for route in detail:
        route.fulfill(json={**state['detail'], 'descriptionHtml': '<p>late server description</p>',
                            'descriptionEditHtml': '<p>late edit source</p>'})
    detail.clear()
    for route in history:
        route.fulfill(json=state['timeline'])
    history.clear()
    page.wait_for_function('!harness.$refs.ticket.timelineLoading')
    expect(editor).to_have_text('unsaved draft survives history and detail')
    page.evaluate("""() => window.dispatchEvent(new CustomEvent('api-cache-updated', {detail:{
        path:'/api/ticket/DL-1', value:{descriptionHtml:'cache description'}, removed:true}}))""")
    expect(editor).to_have_text('unsaved draft survives history and detail')
    page.screenshot(path=str(Path(os.environ.get('LTM_QA_DIR', tmp_path)) / 'independent-ticket-editing.png'))
    assert not failed
