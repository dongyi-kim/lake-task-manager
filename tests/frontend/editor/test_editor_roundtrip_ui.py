"""TipTap 에디터의 실제 브라우저 왕복 회귀 테스트.

정적 문자열 검사나 html_to_wiki 단위 테스트만으로는 다음 실측 회귀를 잡지 못했다.

* 붙여넣은 이미지가 최초 게시에는 보이지만 수정 진입에서 깨짐
* 멘션이 수정 진입에서 회색 평문이 되고 재게시 뒤 파란 링크로 바뀜
* async 멘션 검색 중 이전 기본 추천이 남고 Escape 뒤 ``사용자 없음`` 팝업이 고착
* TipTap 업그레이드 뒤 표·체크박스·콜아웃처럼 schema가 있는 노드가 수정 시 사라짐

기존 DL-9001(본문)·DL-9007(댓글)을 사용한다. 앱은 테스트별 별도 프로세스로 띄우므로
본문·댓글·첨부 mutation은 프로세스 종료와 함께 사라지고 다음 테스트에서는 world가 초기화된다.
Playwright/Chromium이 없는 최소 CI 환경에서는 기존 test_ui_boot와 같은 정책으로 skip한다.
"""
from __future__ import annotations

import base64
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from support.paths import REPO_ROOT
from support.browser import launch_chromium

ROOT = REPO_ROOT
DESCRIPTION_TICKET = "DL-9001"
COMMENT_TICKET = "DL-9007"
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

FORMAT_SELECTORS = {
    "h1": "h1",
    "h2": "h2",
    "h3": "h3",
    "h4": "h4",
    "bold": "strong",
    "italic": "em",
    "strike": "s, del, strike",
    "inline_code": "p code",
    "bullet": "ul:not([data-type='taskList']) > li",
    "ordered": "ol > li",
    "task": "input[type='checkbox']",
    "quote": "blockquote",
    "code_block": "pre code",
    "table_header": "table th",
    "table_cell": "table td",
    "info": ".callout-info",
    "note": ".callout-note",
    "tip": ".callout-tip",
    "success": ".callout-success",
    "warning": ".callout-warning",
    "error": ".callout-error",
}


def _free_port() -> int:
    # Some Windows ephemeral ranges include Chromium-blocked ports (for example10080).
    for _ in range(128):
        with socket.socket() as sock:
            port = 49152 + secrets.randbelow(16384)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError('No free browser-safe fixture port')


def _wait_http(url: str, proc: subprocess.Popen, timeout: float = 30) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"UI test server exited early ({proc.returncode})")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:  # noqa: S310 — localhost fixture
                if response.status == 200:
                    return
        except Exception:  # noqa: BLE001 — 기동 중 연결 거부는 정상
            time.sleep(0.1)
    raise RuntimeError("UI test server did not become healthy")


@pytest.fixture()
def editor_browser(request, tmp_path):
    sync_playwright = pytest.importorskip(
        "playwright.sync_api", reason="playwright 미설치 — 브라우저 UI 개발 테스트")
    # 대부분의 에디터 회귀는 지연과 무관하므로 기본 0ms. 응답 역전·검색 중 피드백처럼
    # 시간창 자체가 검증 대상인 테스트만 indirect parametrization으로 지연을 명시한다.
    options = getattr(request, "param", 0)
    jeditor = isinstance(options, dict) and options.get("format") == "html"
    latency_ms = int(options.get("latency_ms", 0) if isinstance(options, dict) else options)
    port = _free_port()
    run_dir = tmp_path / "editor-roundtrip-ui"
    run_dir.mkdir()
    upload_path = run_dir / "file-picker.png"
    upload_path.write_bytes(PNG_1X1)
    env = os.environ.copy()
    env.update({
        "JIRA_ENV": "mock",
        "APP_PORT": str(port),
        "LAKE_NO_WINDOW": "1",
        "APP_PORT": str(port),  # Origin validation must use the same port as the fixture server.
        "LAKE_MOCK_LATENCY_MS": str(latency_ms),
        # Local-only writes validate Host/Origin against the configured listener.
        "APP_PORT": str(port),
        # Preferences, MCP credentials and auth state must be as isolated as the Jira cache.
        "LAKE_CACHE_DIR": str(run_dir),
        "CACHE_DB_PATH": str(run_dir / "cache.sqlite3"),
    })
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
               "--port", str(port), "--log-level", "warning"]
    if jeditor:
        env.update({"DESCRIPTION_FORMAT": "html", "COMMENT_FORMAT": "html"})
        # jira820 emulates native wiki Jira. This test-only upstream renderer models JEditor's
        # HTML field while retaining its real mock endpoints, attachments, auth and storage.
        command = [sys.executable, "-c", "\n".join([
            "import jira820.serialize as serializer",
            "original = serializer.render_wiki",
            "serializer.render_wiki = lambda body, *args: body if (body or '').lstrip().startswith('<') else original(body, *args)",
            "from app.main import app, _client",
            # Inspect/seed the mock upstream's stored HTML without passing through LTM's display
            # sanitizer. These routes exist only in this test process, never in the app router.
            "@app.get('/__editor_test__/stored/{key}')",
            "def stored(key: str):",
            "    assert key in ('DL-9001', 'DL-9007')",
            "    issue = _client.provider.get_json('/rest/api/2/issue/' + key)",
            "    comments = _client.provider.get_json('/rest/api/2/issue/' + key + '/comment')",
            "    return {'description': issue['fields'].get('description'), 'comments': comments['comments']}",
            "@app.post('/__editor_test__/seed/{key}')",
            "def seed(key: str, body: dict):",
            "    assert key in ('DL-9001', 'DL-9007')",
            "    if 'description' in body:",
            "        _client.provider.put_json('/rest/api/2/issue/' + key, {'fields': {'description': body['description']}})",
            "    if 'comment' in body:",
            "        _client.provider.post_json('/rest/api/2/issue/' + key + '/comment', {'body': body['comment']})",
            "    return {'ok': True}",
            "app.router.routes[:] = app.router.routes[-2:] + app.router.routes[:-2]",
            "import uvicorn",
            f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')",
        ])]
    log_path = run_dir / "server.log"
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        command,
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    browser = None
    try:
        _wait_http(f"http://127.0.0.1:{port}/api/health", proc)
        with sync_playwright.sync_playwright() as playwright:
            browser = launch_chromium(playwright)
            page = browser.new_page(viewport={"width": 1720, "height": 1080})
            page.set_default_timeout(20_000)
            errors: list[str] = []
            capacity_refusals: dict[str, list[str]] = {}
            request.node.editor_pending_read_retries = capacity_refusals
            recovered_refusals = []
            page.on("pageerror", lambda exc: errors.append(str(exc)[:400]))
            def response_error(response):
                # Safe reads retry admission refusals and invalidated snapshots. Keep
                # each response as an error until that exact GET URL really recovers.
                if 200 <= response.status < 300 and response.request.method == "GET":
                    for error in capacity_refusals.pop(response.url, []):
                        errors.remove(error)
                        recovered_refusals.append(error)
                if response.status < 400 or "/api/" not in response.url or "/api/favicon" in response.url:
                    return
                try:
                    detail = response.text()[:300]
                except Exception:  # The page may already be closing after a failed assertion.
                    detail = ""
                error = f"HTTP {response.status} {response.url} {detail}"
                errors.append(error)
                if response.status in (429, 503) and response.request.method == "GET":
                    try:
                        payload = response.json()
                    except Exception:
                        return
                    admission_retry = (response.status == 429 and payload.get("code") == "request_capacity"
                                       and payload.get("executed") is False)
                    snapshot_retry = (response.status == 503 and payload.get("code") == "query_state_changed"
                                      and payload.get("needLogin") is False and not payload.get("uncertain"))
                    if (admission_retry or snapshot_retry) and payload.get("retryable") is True:
                        capacity_refusals.setdefault(response.url, []).append(error)
            page.on("response", response_error)
            try:
                yield page, f"http://127.0.0.1:{port}", errors, upload_path
            finally:
                request.node.user_properties.append(("recovered_capacity_refusals", len(recovered_refusals)))
                if browser is not None:
                    browser.close()
                    browser = None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log.close()


def _open_ticket(page, base: str, key: str) -> None:
    page.goto(f"{base}/browse/{key}?ui-roundtrip=1", wait_until="load", timeout=45_000)
    page.wait_for_function("() => !!window.__lakeUp", timeout=20_000)
    page.get_by_text(key, exact=True).first.wait_for(state="visible")
    page.locator(".tkt-main").wait_for(state="visible")


def _rich_html(prefix: str, *, section: bool) -> str:
    divider = (f'<div class="sec-title-node">{prefix}-SECTION</div>'
               f'<p>{prefix}-SECTION-BODY</p>') if section else ""
    return "".join([
        f"<h1>{prefix}-H1</h1><h2>{prefix}-H2</h2>",
        f"<h3>{prefix}-H3</h3><h4>{prefix}-H4</h4>",
        f"<p>{prefix}-PLAIN <strong>{prefix}-BOLD</strong> ",
        f"<em>{prefix}-ITALIC</em> <s>{prefix}-STRIKE</s> ",
        f"<code>{prefix}-INLINE-count(*)</code></p>",
        f'<p style="text-align:center"><span style="font-family:serif;color:#dc2626;',
        f'background-color:#fef08a">{prefix}-STYLE</span></p>',
        f"<ul><li>{prefix}-BULLET</li></ul><ol><li>{prefix}-ORDERED</li></ol>",
        '<ul data-type="taskList">'
        '<li data-type="taskItem" data-checked="true"><label><input type="checkbox" checked></label>'
        f"<div>{prefix}-TASK-DONE</div></li>"
        '<li data-type="taskItem" data-checked="false"><label><input type="checkbox"></label>'
        f"<div>{prefix}-TASK-TODO</div></li></ul>",
        f"<blockquote><p>{prefix}-QUOTE</p></blockquote>",
        f'<pre><code class="language-sql">{prefix}-SQL select count(*) from dual</code></pre>',
        f'<div class="callout callout-info"><p>{prefix}-INFO</p></div>',
        f'<div class="callout callout-note"><p>{prefix}-NOTE</p></div>',
        f'<div class="callout callout-tip"><p>{prefix}-TIP</p></div>',
        f'<div class="callout callout-success"><p>{prefix}-SUCCESS</p></div>',
        f'<div class="callout callout-warning"><p>{prefix}-WARNING</p></div>',
        f'<div class="callout callout-error"><p>{prefix}-ERROR</p></div>',
        '<table><tbody><tr><th>종류</th><th>값</th></tr><tr>'
        f"<td>{prefix}-TABLE</td><td><code>{prefix}-CELL-CODE</code></td></tr></tbody></table>",
        f'<p><a href="https://example.com/{prefix.lower()}">{prefix}-WEB-LINK</a> '
        f'<a href="/browse/DL-9001">{prefix}-JIRA-LINK</a> '
        '<span class="mention" data-type="mention" data-id="test.ui02" '
        f'data-label="UI픽스처02">@UI픽스처02</span> {prefix}-MENTION</p>',
        divider,
    ])


def _replace_with_rich_content(page, editor, prefix: str, *, section: bool,
                               image_name: str, upload_path: Path) -> None:
    editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    html = _rich_html(prefix, section=section)
    editor.evaluate(
        """(el, html) => {
          el.focus();
          const data = new DataTransfer();
          data.setData('text/html', html);
          data.setData('text/plain', el.textContent || 'rich content');
          el.dispatchEvent(new ClipboardEvent('paste', {
            bubbles: true, cancelable: true, clipboardData: data,
          }));
        }""",
        html,
    )
    editor.get_by_text(f"{prefix}-PLAIN", exact=False).wait_for()
    # 1) 실제 이미지 버튼 → OS file chooser 경로.
    shell = editor.locator("xpath=ancestor::div[contains(@class,'cmt-editor')][1]")
    with page.expect_file_chooser() as chooser_info:
        shell.locator("button[title='이미지']").click()
    chooser_info.value.set_files(str(upload_path))
    editor.locator("img[src^='blob:']").first.wait_for(state="visible")

    # 2) 클립보드 이미지 붙여넣기 경로.
    editor.evaluate(
        """(el, payload) => {
          el.focus();
          const bytes = Uint8Array.from(atob(payload.base64), c => c.charCodeAt(0));
          const data = new DataTransfer();
          data.items.add(new File([bytes], payload.name, {type: 'image/png'}));
          el.dispatchEvent(new ClipboardEvent('paste', {
            bubbles: true, cancelable: true, clipboardData: data,
          }));
        }""",
        {"base64": base64.b64encode(PNG_1X1).decode("ascii"), "name": "clipboard-" + image_name},
    )
    editor.locator("img[src^='blob:']").nth(1).wait_for(state="visible")

    # 3) 사용자가 파일을 에디터 위에 끌어 놓는 DragEvent 경로.
    drag_data = page.evaluate_handle(
        """payload => {
          const bytes = Uint8Array.from(atob(payload.base64), c => c.charCodeAt(0));
          const data = new DataTransfer();
          data.items.add(new File([bytes], payload.name, {type: 'image/png'}));
          return data;
        }""",
        {"base64": base64.b64encode(PNG_1X1).decode("ascii"), "name": "drag-" + image_name},
    )
    editor.dispatch_event("dragenter", {"dataTransfer": drag_data})
    editor.dispatch_event("dragover", {"dataTransfer": drag_data})
    editor.dispatch_event("drop", {"dataTransfer": drag_data})
    editor.locator("img[src^='blob:']").nth(2).wait_for(state="visible")

    # 4) Excel 셀 복사는 HTML/TSV와 PNG 미리보기를 동시에 제공한다. 표를 우선해야 하며
    # PNG는 별도 이미지로 들어가면 안 된다. 이 표도 아래의 두 번 게시 왕복을 함께 통과한다.
    image_count = editor.locator("img[src^='blob:']").count()
    editor.evaluate(
        """(el, payload) => {
          el.focus();
          const bytes = Uint8Array.from(atob(payload.base64), c => c.charCodeAt(0));
          const data = new DataTransfer();
          data.setData('text/html', '<table><tbody><tr><td>' + payload.prefix +
            '-EXCEL-A1</td><td>' + payload.prefix + '-EXCEL-B1</td></tr><tr><td>' +
            payload.prefix + '-EXCEL-A2</td><td>' + payload.prefix + '-EXCEL-B2</td></tr></tbody></table>');
          data.setData('text/plain', payload.prefix + '-EXCEL-A1\\t' + payload.prefix +
            '-EXCEL-B1\\r\\n' + payload.prefix + '-EXCEL-A2\\t' + payload.prefix + '-EXCEL-B2');
          data.items.add(new File([bytes], 'excel-preview.png', {type: 'image/png'}));
          el.dispatchEvent(new ClipboardEvent('paste', {
            bubbles: true, cancelable: true, clipboardData: data,
          }));
        }""",
        {"base64": base64.b64encode(PNG_1X1).decode("ascii"), "prefix": prefix},
    )
    editor.get_by_text(f"{prefix}-EXCEL-B2", exact=True).wait_for(state="visible")
    assert editor.locator("img[src^='blob:']").count() == image_count
    _assert_editor_schema(editor, prefix, expect_blob=True, full_styles=True)


def _assert_editor_schema(editor, prefix: str, *, expect_blob: bool = False,
                          full_styles: bool = False,
                          jira_href: str = "/browse/DL-9001") -> None:
    for name, selector in FORMAT_SELECTORS.items():
        assert editor.locator(selector).count() >= 1, f"editor lost {name}: {prefix}"
    assert editor.get_by_text(f"{prefix}-PLAIN", exact=False).count() == 1
    assert editor.get_by_text(f"{prefix}-EXCEL-B2", exact=True).count() == 1
    assert editor.locator("span[data-type='mention'][data-id='test.ui02']").count() == 1
    table_wrapper = editor.locator(".tableWrapper").first
    assert table_wrapper.evaluate("el => getComputedStyle(el).overscrollBehaviorY") == "auto"
    assert editor.evaluate(
        "el => getComputedStyle(el.closest('.cmt-ed-host')).overscrollBehaviorY") == "auto"
    jira_link = editor.locator(f"a[href='{jira_href}']")
    assert jira_link.count() == 1
    assert "jira-badge-detail" in (jira_link.get_attribute("class") or "")
    style = editor.evaluate(
        """(el, needle) => {
          const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
          let node;
          while ((node = walker.nextNode())) {
            if ((node.data || '').trim() !== needle) continue;
            const parent = node.parentElement;
            const computed = getComputedStyle(parent);
            return {attr: parent.getAttribute('style') || '', color: computed.color,
                    background: computed.backgroundColor, font: computed.fontFamily};
          }
          return null;
        }""",
        f"{prefix}-STYLE",
    )
    assert style is not None, editor.inner_html()[:12000]
    assert style["color"] == "rgb(220, 38, 38)"
    if full_styles:
        assert style["background"] == "rgb(254, 240, 138)"
        assert "serif" in style["font"].lower()
        assert "text-align" in (editor.get_by_text(f"{prefix}-STYLE", exact=True)
                                .locator("xpath=ancestor::p[1]").get_attribute("style") or "")
    if expect_blob:
        assert editor.locator("img[src^='blob:']").count() >= 3


def _assert_reopened_images(editor) -> None:
    images = editor.locator("img[src*='/api/img?u=']")
    assert images.count() >= 3, editor.inner_html()[-8000:]
    for index in range(images.count()):
        image = images.nth(index)
        image.evaluate(
            "img => new Promise(resolve => { if (img.complete) resolve(); "
            "else { img.onload=resolve; img.onerror=resolve; } })")
        assert image.evaluate("img => img.naturalWidth") > 0, f"reopened image {index} is broken"
    else:
        images = editor.locator("img[src*='/api/img?u=']")
        assert images.count() >= 3
        for index in range(images.count()):
            image = images.nth(index)
            image.wait_for(state="visible")
            image.evaluate("img => new Promise(resolve => { if (img.complete) resolve(); else { img.onload=resolve; img.onerror=resolve; } })")
            assert image.evaluate("img => img.naturalWidth") > 0, f"edit image {index} is broken"


def _assert_rendered(scope, prefix: str, *, expect_section: bool = False) -> None:
    for name, selector in FORMAT_SELECTORS.items():
        assert scope.locator(selector).count() >= 1, (
            f"render lost {name}: {prefix}\n{scope.inner_html()[:12000]}")
    assert scope.get_by_text(f"{prefix}-PLAIN", exact=False).count() >= 1
    assert scope.get_by_text(f"{prefix}-EXCEL-B2", exact=True).count() == 1
    assert scope.locator(".mention-badge, a.user-hover[href*='ViewProfile.jspa']").count() >= 1
    assert scope.locator("a[href='https://example.com/%s']" % prefix.lower()).count() == 1
    # 붙여넣은 Jira URL/링크 노드는 게시·수정·재게시 뒤에도 Detailed를 유지한다.
    assert scope.locator(".jira-badge-detail[data-key='DL-9001']").count() == 1
    images = scope.locator("img[src*='/api/img?u=']")
    assert images.count() >= 3
    for index in range(images.count()):
        image = images.nth(index)
        image.evaluate("img => new Promise(resolve => { if (img.complete) resolve(); else { img.onload=resolve; img.onerror=resolve; } })")
        assert image.evaluate("img => img.naturalWidth") > 0, f"render image {index} is broken"
    for selector in ("table", "table th", "table td"):
        border = scope.locator(selector).first.evaluate(
            "el => { const s=getComputedStyle(el); return [s.borderTopWidth,s.borderTopStyle,s.borderTopColor]; }")
        assert border[0] != "0px" and border[1] != "none"
        assert border[2] not in ("transparent", "rgba(0, 0, 0, 0)")
    if expect_section:
        assert scope.locator(".tkt-desc-box p", has_text=f"{prefix}-SECTION-BODY").count() == 1


def _assert_mention_popup_lifecycle(page, editor) -> None:
    editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    editor.press_sequentially("@강", delay=180)
    popup = page.locator(".mention-popup")
    candidate = popup.locator(".mn-item", has_text="강수아")
    candidate.wait_for(state="visible", timeout=15_000)
    assert "정한울" not in popup.inner_text(), "stale recent user remained in final results"
    page.keyboard.press("Escape")
    popup.wait_for(state="detached", timeout=3_000)
    assert page.get_by_text("사용자 없음", exact=True).count() == 0

    # 실제 검색 결과를 선택해 TipTap mention 노드가 생성되는 경로도 거친다.
    editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    editor.press_sequentially("@강수아", delay=120)
    candidate = page.locator(".mention-popup .mn-item", has_text="강수아")
    candidate.wait_for(state="visible", timeout=15_000)
    candidate.click()
    assert editor.locator("span[data-type='mention'][data-id='skcc.i2088']").count() == 1


def _append_second_publish(page, editor, marker: str) -> None:
    editor.click()
    page.keyboard.press("Control+End")
    page.keyboard.press("Enter")
    page.keyboard.type(marker)


@pytest.mark.parametrize("editor_browser", [{"format": "wiki"}, {"format": "html"}], indirect=True)
def test_description_and_comment_all_formats_survive_two_ui_publish_cycles(editor_browser):
    page, base, errors, upload_path = editor_browser
    _open_ticket(page, base, DESCRIPTION_TICKET)
    # Submission resolves local ticket links to the configured Jira origin. Reopening must
    # preserve that exact destination and the detailed badge, not the pasted relative URL.
    health = page.request.get(base + "/api/health")
    assert health.ok
    jira_base = health.json()["jiraBase"].rstrip("/")
    assert jira_base
    stored_jira_href = jira_base + "/browse/DL-9001"

    # ── 본문: 작성 → 제출 → 렌더 → 수정 → 제출 → 렌더 ──
    page.locator("button.sec-edit").first.click()
    desc_editor = page.locator(".tkt-desc-edit .ProseMirror")
    desc_editor.wait_for(state="visible")
    _assert_mention_popup_lifecycle(page, desc_editor)
    _replace_with_rich_content(page, desc_editor, "DESC", section=True,
                               image_name="description-roundtrip.png", upload_path=upload_path)
    page.locator(".tkt-desc-edit-f button.primary").click()
    page.locator(".tkt-desc-edit").wait_for(state="detached", timeout=20_000)
    page.get_by_text("DESC-PLAIN", exact=False).first.wait_for()
    _assert_rendered(page.locator(".tkt-main"), "DESC", expect_section=True)

    page.locator("button.sec-edit").first.click()
    desc_editor = page.locator(".tkt-desc-edit .ProseMirror")
    desc_editor.wait_for(state="visible")
    _assert_editor_schema(desc_editor, "DESC", jira_href=stored_jira_href)
    _assert_reopened_images(desc_editor)
    _append_second_publish(page, desc_editor, "DESC-SECOND-PUBLISH")
    page.locator(".tkt-desc-edit-f button.primary").click()
    page.locator(".tkt-desc-edit").wait_for(state="detached", timeout=20_000)
    page.get_by_text("DESC-SECOND-PUBLISH", exact=False).first.wait_for()
    _assert_rendered(page.locator(".tkt-main"), "DESC", expect_section=True)

    # ── 댓글: 작성 → 제출 → 렌더 → 수정 → 제출 → 렌더 ──
    _open_ticket(page, base, COMMENT_TICKET)
    page.get_by_role("button", name="＋ 댓글 달기").click()
    comment_editor = page.locator(".tkt-compose-editor .ProseMirror")
    comment_editor.wait_for(state="visible")
    _assert_mention_popup_lifecycle(page, comment_editor)
    _replace_with_rich_content(page, comment_editor, "COMMENT", section=False,
                               image_name="comment-roundtrip.png", upload_path=upload_path)
    page.locator(".tkt-compose-editor button.cmt-ed-btn.primary").click()
    page.locator(".tkt-compose-editor").wait_for(state="detached", timeout=20_000)
    comment_body = page.locator(".tkt-cmt-b", has_text="COMMENT-PLAIN")
    comment_body.wait_for(state="visible")
    _assert_rendered(comment_body, "COMMENT")

    comment_row = page.locator(".tkt-cmt", has=comment_body)
    comment_row.get_by_role("button", name="수정", exact=True).click()
    # 본문이 에디터로 교체되면 `has=comment_body` 조건은 더 이상 성립하지 않는다.
    comment_editor = page.locator(".tkt-comments .tkt-cmt .ProseMirror")
    page.wait_for_function(
        "() => !!document.querySelector('.tkt-cmt .ProseMirror[contenteditable=true]') || "
        "!!document.querySelector('.tkt-cmt-err')?.textContent.trim()",
        timeout=45_000,
    )
    assert comment_editor.is_visible(), (
        f"comment editor did not open; errors={errors}; "
        f"ui={page.locator('.tkt-cmt-err').all_inner_texts()}")
    _assert_editor_schema(comment_editor, "COMMENT", jira_href=stored_jira_href)
    _assert_reopened_images(comment_editor)
    _append_second_publish(page, comment_editor, "COMMENT-SECOND-PUBLISH")
    page.locator(".tkt-comments .tkt-cmt .cmt-ed-bar > button.primary").click()
    comment_editor.wait_for(state="detached", timeout=20_000)
    comment_body = page.locator(".tkt-cmt-b", has_text="COMMENT-SECOND-PUBLISH")
    comment_body.wait_for(state="visible")
    _assert_rendered(comment_body, "COMMENT")

    assert not errors, f"browser page errors: {errors}"


def test_existing_editor_regression_fixtures_render_in_browser(editor_browser):
    page, base, errors, _upload_path = editor_browser
    fixtures = [
        ("DL-9001", ("h2", "table", "pre code", "blockquote", ".callout-info", "img", ".mention-badge")),
        ("DL-9002", ("h1", "h2", "h3", "h4")),
        # wiki 링크 문법으로 URL을 넣은 픽스처이므로 라벨이 키 하나여도 Detailed다.
        ("DL-9004", (".tkt-desc-box .jira-badge-detail[data-key='DL-5005']",)),
        ("DL-9005", ("a[href*='confluence.corp.example']",)),
        ("DL-9006", (".fchip",)),
        ("DL-9007", (".tkt-cmt-b", ".mention-badge", ".tkt-cmt-b .jira-badge")),
        ("DL-9017", (".tkt-desc-box table", ".tkt-desc-box pre code", ".tkt-desc-box blockquote")),
        ("DL-9036", (".file-badge", ".fchip")),
    ]
    for key, checks in fixtures:
        errors.clear()
        _open_ticket(page, base, key)
        for selector in checks:
            page.locator(selector).first.wait_for(state="visible", timeout=15_000)
        assert not errors, f"{key} browser page errors: {errors}"


def test_section_kv_table_does_not_trap_dialog_vertical_wheel(editor_browser):
    """영역 구분에서 생성된 표 위의 세로 휠은 다이얼로그 본문을 계속 스크롤한다."""
    page, base, errors, _upload_path = editor_browser
    page.goto(f"{base}/#/mytasks", wait_until="load", timeout=45_000)
    page.wait_for_function("() => !!window.__lakeUp", timeout=20_000)
    page.get_by_role("button", name="검색 /").click()
    search = page.get_by_role("textbox", name="Jira · Confluence · Bitbucket 통합 검색…")
    search.fill("DL-9018")
    result = page.locator(".sr-item", has_text="DL-9018").first
    result.wait_for(state="visible", timeout=20_000)
    result.click()

    body = page.locator(".tkt-ov .tkt-body")
    table = page.locator(".tkt-ov .tkt-desc-box .kv-table").first
    table.wait_for(state="visible")
    assert table.evaluate("el => getComputedStyle(el).overscrollBehaviorY") == "auto"
    table.scroll_into_view_if_needed()
    box = table.bounding_box()
    assert box is not None
    before = body.evaluate("el => el.scrollTop")

    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, 420)
    page.wait_for_function(
        "before => document.querySelector('.tkt-body').scrollTop > before",
        arg=before,
        timeout=3_000,
    )

    assert not errors, f"browser page errors: {errors}"


def test_editor_table_does_not_trap_ticket_dialog_vertical_wheel(editor_browser):
    """TipTap 표와 편집창의 끝을 지난 세로 휠은 다이얼로그 본문으로 이어진다."""
    page, base, errors, _upload_path = editor_browser
    page.goto(f"{base}/#/mytasks", wait_until="load", timeout=45_000)
    page.wait_for_function("() => !!window.__lakeUp", timeout=20_000)
    page.get_by_role("button", name="검색 /").click()
    search = page.get_by_role("textbox", name="Jira · Confluence · Bitbucket 통합 검색…")
    search.fill("DL-9017")
    result = page.locator(".sr-item", has_text="DL-9017").first
    result.wait_for(state="visible", timeout=20_000)
    result.click()

    overlay = page.locator(".tkt-ov")
    overlay.get_by_role("button", name="수정", exact=True).first.click()
    host = overlay.locator(".cmt-ed-host")
    wrapper = overlay.locator(".cmt-ed-host .tableWrapper").last
    wrapper.wait_for(state="visible")
    assert wrapper.evaluate("el => getComputedStyle(el).overscrollBehaviorY") == "auto"
    assert host.evaluate("el => getComputedStyle(el).overscrollBehaviorY") == "auto"

    # 편집창을 끝까지 내린 뒤 표 위에서 더 내리면, 표 래퍼와 편집창 두 경계를 지나
    # 바깥 티켓 본문이 스크롤되어야 한다.
    host.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    wrapper.scroll_into_view_if_needed()
    body = overlay.locator(".tkt-body")
    # On a tall viewport scrollIntoView can leave the dialog itself at its end too.
    # Keep the editor at its boundary, but leave real outer room for chaining.
    body.evaluate("el => { el.scrollTop = 0; }")
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    host.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    box = wrapper.bounding_box()
    assert box is not None
    before = body.evaluate("el => el.scrollTop")
    assert body.evaluate("el => el.scrollHeight - el.clientHeight") > before
    assert host.evaluate("el => el.scrollHeight-el.clientHeight-el.scrollTop") <= 1
    assert wrapper.evaluate("""el => {
      const r = el.getBoundingClientRect();
      return el.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2));
    }""")
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, 420)
    # Chromium may consume the first wheel on the host's fractional last pixel. A second
    # discrete gesture must chain; do not turn this into a retry-until-pass loop.
    page.wait_for_timeout(150)
    if body.evaluate("el => el.scrollTop") == before:
        page.mouse.wheel(0, 420)
    page.wait_for_function(
        "before => document.querySelector('.tkt-ov .tkt-body').scrollTop > before",
        arg=before, timeout=3_000)

    assert not errors, f"browser page errors: {errors}"


@pytest.mark.parametrize("surface", ["page", "dialog"])
@pytest.mark.parametrize("viewport", [(1720, 1080), (720, 800)])
def test_comment_composer_uses_compact_scoped_height(editor_browser, surface, viewport):
    """도크 경계의 손잡이 위치와 높이·폴딩 상태는 두 티켓 화면에서 같아야 한다."""
    page, base, errors, _upload_path = editor_browser
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    page.add_init_script(
        "localStorage.setItem('cmtEditorH', '700'); "
        "localStorage.removeItem('cmtEditorComposeH');")
    if surface == "page":
        _open_ticket(page, base, COMMENT_TICKET)
    else:
        page.goto(f"{base}/#/mytasks", wait_until="load", timeout=45_000)
        page.wait_for_function("() => !!window.__lakeUp", timeout=20_000)
        page.get_by_role("button", name="검색 /").click()
        page.get_by_role("textbox", name="Jira · Confluence · Bitbucket 통합 검색…").fill(COMMENT_TICKET)
        page.locator(".sr-item", has_text=COMMENT_TICKET).first.click()
        page.locator(".tkt-ov .tkt-main").wait_for(state="visible")
    page.get_by_role("button", name="＋ 댓글 달기").click()

    editor = page.locator(".tkt-compose-editor .ProseMirror")
    host = page.locator(".tkt-compose-editor .cmt-ed-host")
    handle = page.get_by_role("separator", name="댓글 작성창 높이 조절")
    hide = page.get_by_role("button", name="댓글 작성창 가리기")

    def assert_dock_controls():
        geometry = page.locator(".tkt-compose-dock").evaluate("""dock => {
            const rect = el => el.getBoundingClientRect();
            const d = rect(dock), button = dock.querySelector('.tkt-compose-hide');
            const b = rect(button), h = rect(dock.querySelector('.tkt-compose-resize'));
            const label = rect(button.querySelector('b'));
            const chevron = rect(button.querySelector('.tkt-compose-hide-chevron'));
            const hit = y => button.contains(document.elementFromPoint(b.x + b.width / 2, y));
            return {
                borderY: d.top + parseFloat(getComputedStyle(dock).borderTopWidth) / 2,
                dockCenterX: d.x + d.width / 2,
                buttonCenterX: b.x + b.width / 2, buttonCenterY: b.y + b.height / 2,
                handleCenterY: h.y + h.height / 2,
                toolbarTop: rect(dock.querySelector('.cmt-editor')).top, buttonBottom: b.bottom,
                labelAboveChevron: label.y + label.height / 2 < chevron.y + chevron.height / 2,
                upperHit: hit(b.top + 2), lowerHit: hit(b.bottom - 2),
            };
        }""")
        assert abs(geometry["buttonCenterX"] - geometry["dockCenterX"]) < 0.6, geometry
        assert abs(geometry["buttonCenterY"] - geometry["borderY"]) < 0.6, geometry
        assert abs(geometry["handleCenterY"] - geometry["borderY"]) < 0.6, geometry
        assert geometry["buttonBottom"] < geometry["toolbarTop"], geometry
        assert geometry["labelAboveChevron"] and geometry["upperHit"] and geometry["lowerHit"], geometry
        return geometry

    editor.wait_for(state="visible")
    handle.wait_for(state="visible")
    geometry = assert_dock_controls()
    print(f"comment dock {surface} {viewport}: {geometry}")
    initial = host.evaluate("el => el.getBoundingClientRect().height")
    assert 175 <= initial <= 185, f"compact comment height expected 180px, got {initial}"
    assert page.evaluate("localStorage.getItem('cmtEditorH')") == "700"

    editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.type("댓글 높이 조절 초안")
    box = handle.bounding_box()
    assert box is not None
    # 중앙은 가리기 버튼이 경계 위에 겹친다. 실제 사용자가 잡는 좌측 경계 띠를 끈다.
    drag_x = box["x"] + min(80, box["width"] / 4)
    page.mouse.move(drag_x, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(drag_x, box["y"] - 80, steps=8)
    page.mouse.up()
    resized = host.evaluate("el => el.getBoundingClientRect().height")
    assert resized >= initial + 60, f"top resize did not grow editor: {initial} -> {resized}"
    assert int(page.evaluate("localStorage.getItem('cmtEditorComposeH')")) == round(resized)
    assert page.evaluate("localStorage.getItem('cmtEditorH')") == "700"
    assert_dock_controls()

    hide.click()
    folded = page.locator("button.tkt-cmt-addbtn.draft")
    folded.wait_for(state="visible")
    handle.wait_for(state="hidden")
    hide.wait_for(state="hidden")
    assert "댓글 높이 조절 초안" in folded.inner_text()
    folded.click()
    assert "댓글 높이 조절 초안" in editor.inner_text()
    assert host.evaluate("el => el.getBoundingClientRect().height") == resized
    assert_dock_controls()

    page.get_by_title("에디터 최대화", exact=True).click()
    maximized = page.locator(".tkt-compose-editor .cmt-editor.maximized")
    maximized.wait_for(state="visible")
    handle.wait_for(state="hidden")
    max_box, hide_box = maximized.bounding_box(), hide.bounding_box()
    assert max_box is not None and hide_box is not None
    assert abs(hide_box["y"] + hide_box["height"] / 2 - max_box["y"]) < 1
    hide.click()
    folded.wait_for(state="visible")
    folded.click()
    maximized.wait_for(state="visible")
    assert "댓글 높이 조절 초안" in editor.inner_text()
    page.get_by_title("최대화 해제", exact=True).click()
    handle.wait_for(state="visible")
    assert host.evaluate("el => el.getBoundingClientRect().height") == resized
    assert_dock_controls()

    reset_box = handle.bounding_box()
    assert reset_box is not None
    reset_x = reset_box["x"] + min(80, reset_box["width"] / 4)
    page.mouse.dblclick(reset_x, reset_box["y"] + reset_box["height"] / 2)
    reset = host.evaluate("el => el.getBoundingClientRect().height")
    assert 175 <= reset <= 185
    assert page.evaluate("localStorage.getItem('cmtEditorComposeH')") is None
    assert_dock_controls()
    assert not errors, f"browser page errors: {errors}"


@pytest.mark.parametrize("editor_browser", [800], indirect=True)
def test_comment_mention_search_enriches_context_name_under_delay(editor_browser):
    """검색 중 피드백과 local→server 이름 보강만 800ms 지연을 주어 검증한다."""
    page, base, errors, _upload_path = editor_browser
    _open_ticket(page, base, COMMENT_TICKET)
    page.get_by_role("button", name="＋ 댓글 달기").click()
    editor = page.locator(".tkt-compose-editor .ProseMirror")
    editor.wait_for(state="visible")

    # 이 티켓 담당자는 로컬 후보에서 짧은 이름만 가진다. 검색 중에는 이전 후보를 숨기고,
    # 기존 검색 응답이 오면 같은 id의 full displayName으로 보강한다(별도 상세 호출 없음).
    editor.press_sequentially("@UI픽스처02", delay=120)
    page.get_by_text("사용자 검색 중…", exact=True).wait_for(state="visible", timeout=3_000)
    popup = page.locator(".mention-popup")
    assert popup.locator(".mn-item").count() == 0
    candidate = popup.locator(".mn-item", has_text="UI픽스처02")
    candidate.wait_for(state="visible", timeout=15_000)
    assert candidate.locator(".mn-nm").inner_text() == "UI픽스처02 TEST"
    page.keyboard.press("Escape")
    popup.wait_for(state="detached", timeout=3_000)
    assert page.get_by_text("사용자 없음", exact=True).count() == 0
    assert not errors, f"browser page errors: {errors}"


@pytest.mark.parametrize("editor_browser", [800], indirect=True)
def test_field_pickers_show_none_context_and_recent_items_before_delayed_results(editor_browser):
    """800ms Jira 지연 중에도 없음·티켓 관련자·최근 Epic은 첫 프레임에 보인다."""
    page, base, errors, _upload_path = editor_browser
    _open_ticket(page, base, "DL-9000")             # 최근 Epic을 UI 동작으로 기록
    # `_open_ticket`의 key/header는 본문 응답 전에도 보인다. 실제 티켓이 로드되어 로컬 최근항목에
    # 기록된 뒤 이동해야, 지연 중 라우트 전환 취소를 최근 열람으로 오인하지 않는다.
    page.locator(".tb-sum").get_by_text("[UI] UI 회귀 검증 픽스처", exact=True).wait_for()
    _open_ticket(page, base, DESCRIPTION_TICKET)     # 최근 Task + 소속 Epic을 UI 동작으로 기록

    assignee = page.locator("button[title='담당자 수정']")
    assignee.wait_for(state="visible", timeout=30_000)
    started = time.monotonic()
    assignee.click()
    people = page.locator(".fe-pop.users")
    people.get_by_text("없음", exact=True).wait_for(state="visible", timeout=500)
    people.get_by_text("UI픽스처01 TEST", exact=True).wait_for(state="visible", timeout=500)
    people.get_by_text("없음", exact=True).click()
    people.wait_for(state="detached", timeout=500)       # 800ms 저장 요청보다 먼저 닫혀야 한다
    assert time.monotonic() - started < 0.75

    epic = page.locator("button[title='소속 Epic 수정']")
    epic.wait_for(state="visible")
    started = time.monotonic()
    epic.click()
    epic_popup = page.locator(".fe-pop.wide")
    epic_popup.get_by_text("없음", exact=True).wait_for(state="visible", timeout=500)
    epic_popup.get_by_text("DL-9000", exact=True).wait_for(state="visible", timeout=500)
    epic_popup.get_by_text("없음", exact=True).click()
    epic_popup.wait_for(state="detached", timeout=500)
    assert time.monotonic() - started < 0.75

    # 생성창 상위 Epic 선택도 서버 options보다 `Epic 없음`과 최근 Epic을 먼저 그린다.
    page.get_by_role("button", name="티켓 추가").click()
    page.get_by_role("button", name=re.compile(r"^Task 추가하기")).click()
    candidates = page.locator(".nk-cands")
    started = time.monotonic()
    candidates.get_by_text("Epic 없음", exact=True).wait_for(state="visible", timeout=500)
    candidates.get_by_text("DL-9000", exact=True).wait_for(state="visible", timeout=500)
    candidates.get_by_text("Epic 없음", exact=True).click()
    type_trigger = page.locator("button[title='티켓 타입 수정']")
    type_trigger.wait_for(state="visible", timeout=500)
    type_trigger.click()
    page.locator(".fe-pop .fe-i", has_text="Task").first.wait_for(state="visible", timeout=500)
    assert time.monotonic() - started < 0.75
    assert not errors, f"browser page errors: {errors}"
