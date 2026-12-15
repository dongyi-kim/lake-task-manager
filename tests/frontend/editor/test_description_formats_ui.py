"""Description defaults and incoming checklists exercise real TipTap and native Jira storage."""
import os
from pathlib import Path

import pytest

from frontend.editor.test_editor_roundtrip_ui import editor_browser, _open_ticket
from frontend.editor.test_code_paste_ui import _paste, _replace


def _mount_editor(page, **props):
    page.evaluate("""async props => {
      window.formatApp?.unmount(); document.querySelector('#format-harness')?.remove();
      const host=document.createElement('div');host.id='format-harness';document.body.append(host);
      const {createApp}=await import('/vendor/vue.esm-browser.prod.js');
      const {default:Editor}=await import('/components/ui/CommentEditor.js');
      window.formatApp=createApp(Editor,{ticketKey:'DL-9007',kind:'description',...props,
        submitFn:async html=>{window.formatSubmitted=html;return {ok:true}}});
      window.formatVm=window.formatApp.mount(host);
    }""", props)
    page.wait_for_function("() => window.formatVm.ready")
    return page.locator('#format-harness .ProseMirror')


def test_description_formats_preserve_content_drafts_and_empty_submission(editor_browser):
    page, base, errors, _ = editor_browser
    page.goto(base)
    editor = _mount_editor(page, draftScope='format-empty')
    assert editor.locator('h2').all_text_contents() == ['배경·목적', '작업 내용', '완료 조건', '참고 자료']
    assert editor.locator('li[data-checked] input[type=checkbox]').count() == 1
    assert page.evaluate('window.formatVm.htmlValue()') == ''
    assert page.evaluate("""async () => {
      await window.formatVm.flushDraft();
      const {loadDraft}=await import('/lib/draft.js');
      return await loadDraft(window.formatVm.draftKey());
    }""") is None
    page.get_by_role('combobox', name='본문 포맷', exact=True).select_option('operations')
    assert editor.locator('table th').all_text_contents() == ['작업 구분', '원천 → 대상', '범위·변경 내용', '완료 조건']
    editor.locator('table td').first.fill('crm.customer')
    editor.locator('h2').first.evaluate("""el => {
      const r=document.createRange();r.selectNodeContents(el);
      const s=window.getSelection();s.removeAllRanges();s.addRange(r);
    }""")
    page.get_by_role('combobox', name='본문 포맷', exact=True).select_option('development')
    assert editor.locator('table td').first.inner_text() == 'crm.customer'
    assert 'crm.customer' in page.evaluate('window.formatVm.htmlValue()')
    awaitable = "async () => {await window.formatVm.flushDraft();}"
    page.evaluate(awaitable)
    editor = _mount_editor(page, draftScope='format-empty')
    assert page.evaluate('window.formatVm.restored') is True
    assert editor.locator('table td').first.inner_text() == 'crm.customer'
    assert editor.locator('h2').count() == 8
    editor = _mount_editor(page, kind='comment', draftScope='format-comment')
    assert editor.locator('h2').count() == 0
    assert page.get_by_role('combobox', name='본문 포맷', exact=True).count() == 0
    assert not errors


def test_received_checkbox_html_becomes_editable_nodes_without_losing_context(editor_browser):
    page, base, errors, _ = editor_browser
    page.goto(base)
    source = ('<p>BEFORE <input type="checkbox" checked>DONE<br>'
              '<input type="checkbox">TODO</p><p>AFTER</p>'
              '<pre><code>## literal\n- [x] CODE</code></pre>')
    editor = _mount_editor(page, initial=source, draftScope='format-native')
    assert 'BEFORE' in editor.inner_text() and 'AFTER' in editor.inner_text()
    assert editor.locator('li[data-checked]').count() == 2
    assert editor.locator('li[data-checked=true] > div').inner_text() == 'DONE'
    assert editor.locator('li[data-checked=false] > div').inner_text() == 'TODO'
    assert editor.locator('pre code').inner_text() == '## literal\n- [x] CODE'
    html = page.evaluate("""async () => {
      const {normalizeAiHtml}=await import('/components/editor/contentTransforms.js');
      const input='<h2>완료 조건</h2><ul data-type="taskList"><li data-checked="true">DONE</li><li data-checked="false"><p>TODO</p></li></ul>';
      return normalizeAiHtml(normalizeAiHtml(input));
    }""")
    editor = _mount_editor(page, initial=html, draftScope='format-ai')
    assert editor.locator('input[type=checkbox]').count() == 2
    assert editor.locator('li[data-checked=true] > div').inner_text() == 'DONE'
    assert editor.locator('li[data-checked=false] > div').inner_text() == 'TODO'
    assert not errors


def test_undo_to_untouched_format_clears_earlier_saved_draft(editor_browser):
    page, base, errors, _ = editor_browser
    page.goto(base)
    editor = _mount_editor(page, draftScope='format-undo')
    editor.locator('p').first.click()
    page.keyboard.type('임시로 작성한 내용')
    page.evaluate('async () => {await window.formatVm.flushDraft();}')
    editor.press('Control+Z')
    assert page.evaluate('window.formatVm.isDescriptionTemplate()') is True
    page.evaluate('async () => {await window.formatVm.flushDraft();}')
    _mount_editor(page, draftScope='format-undo')
    assert page.evaluate('window.formatVm.restored') is False
    assert '임시로 작성한 내용' not in editor.inner_text()
    assert not errors


def test_common_format_can_be_inserted_into_existing_description_by_keyboard(editor_browser):
    page, base, errors, _ = editor_browser
    page.goto(base)
    editor = _mount_editor(page, initial='<p>보존할 본문</p>', draftScope='format-existing')
    picker = page.get_by_role('combobox', name='본문 포맷', exact=True)
    picker.focus(); picker.press('Home'); picker.press('Enter')
    assert editor.locator('h2').count() == 4
    assert '보존할 본문' in editor.inner_text()
    picker.focus(); picker.press('Home'); picker.press('Enter')
    assert editor.locator('h2').count() == 8
    assert not errors


def test_switch_format_undo_keeps_scaffolds_out_of_submission(editor_browser):
    page, base, errors, _ = editor_browser
    page.goto(base)
    editor = _mount_editor(page, draftScope='format-history')
    page.get_by_role('combobox', name='본문 포맷', exact=True).select_option('operations')
    editor.press('Control+Z')
    assert editor.locator('h2').all_text_contents() == ['배경·목적', '작업 내용', '완료 조건', '참고 자료']
    assert page.evaluate('window.formatVm.htmlValue()') == ''
    editor.press('Control+Y')
    assert editor.locator('table').count() == 1
    assert page.evaluate('window.formatVm.htmlValue()') == ''
    assert not errors


def test_structural_markdown_preserves_nested_tasks_and_supported_code_fences(editor_browser):
    page, base, errors, _ = editor_browser
    page.goto(base)
    result = page.evaluate(r"""async () => {
      const {markdownEditorHtml}=await import('/components/editor/editorMarkdown.js');
      const html=markdownEditorHtml('## 완료 조건\n- [ ] Parent\n  - [x] Child\n```c++\n- [x] literal\n```\n```sql\nSELECT 1\n```');
      const d=new DOMParser().parseFromString(html,'text/html');
      return {nested:d.querySelectorAll('li > ul li[data-checked=true]').length,
        codes:[...d.querySelectorAll('pre code')].map(n=>[n.className,n.textContent]),
        tasks:d.querySelectorAll('li[data-checked]').length};
    }""")
    assert result == {'nested': 1, 'codes': [['language-c++', '- [x] literal'], ['language-sql', 'SELECT 1']], 'tasks': 2}
    assert not errors


@pytest.mark.parametrize('editor_browser', [{'format': 'html'}, {'format': 'html', 'latency_ms': 800}], indirect=True)
def test_markdown_headings_and_checkboxes_survive_native_jeditor_roundtrip(editor_browser, request):
    page, base, errors, _ = editor_browser
    _open_ticket(page, base, 'DL-9001')
    page.locator('button.sec-edit').first.click()
    editor = page.locator('.tkt-desc-edit .ProseMirror')
    editor.wait_for()
    _replace(page, editor, '## 배경·목적\n진척 확인\n\n## 완료 조건\n- [ ] CUSTOMER 검증\n- [x] ORDER 조건 검토')
    assert editor.locator('h2').all_text_contents() == ['배경·목적', '완료 조건']
    assert editor.locator('li[data-checked]').count() == 2
    for cycle in range(2):
        if cycle:
            page.locator('button.sec-edit').first.click()
            editor.wait_for()
            assert editor.locator('li[data-checked=false] > div').inner_text() == 'CUSTOMER 검증'
            assert editor.locator('li[data-checked=true] > div').inner_text() == 'ORDER 조건 검토'
            editor.locator('li[data-checked=false] input').check()
        page.locator('.tkt-desc-edit-f button.primary').click()
        editor.wait_for(state='detached')
        stored = page.request.get(base + '/__editor_test__/stored/DL-9001').json()['description']
        result = page.evaluate("""html => {
          const d=new DOMParser().parseFromString(html,'text/html');
          return {headings:[...d.querySelectorAll('h2')].map(n=>n.textContent),
            inputs:[...d.querySelectorAll('p > input[type=checkbox]')].map(n=>n.hasAttribute('checked')),
            taskLists:d.querySelectorAll('ul[data-type=taskList]').length};
        }""", stored)
        assert result == {'headings': ['배경·목적', '완료 조건'], 'inputs': [bool(cycle), True], 'taskLists': 0}, stored
    # Mutations can invalidate in-flight picker snapshots. Observe the UI-owned retry;
    # no extra GET, fixed sleep, or suppression of an unrecovered response.
    while request.node.editor_pending_read_retries:
        pending = set(request.node.editor_pending_read_retries)
        page.wait_for_event('response', predicate=lambda r: r.url in pending and r.ok, timeout=20_000)
    evidence = os.environ.get('LTM_UI_EVIDENCE_DIR')
    if evidence:
        delayed = request.node.callspec.params['editor_browser'].get('latency_ms', 0)
        page.screenshot(path=str(Path(evidence) / ('description-format-delayed.png' if delayed else 'description-format.png')))
    assert not errors
