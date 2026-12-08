"""Real Settings diagnostics surface with local HTTP fixtures and no user data."""
import json
from datetime import datetime, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import re
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from frontend.shell.test_workspace_admin_ui import admin_ui, _evidence  # noqa: F401
from support.paths import STATIC_ROOT
from support.request_notices import notice_details


@pytest.fixture(scope='module')
def download_response():
    """Edge cancels routed downloads; this endpoint must reach real local HTTP."""
    payload = {}
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if not self.path.startswith('/api/app/diagnostics?'):
                return super().do_GET()
            body = json.dumps(payload['value']).encode('utf8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', 'attachment; filename="ltm-incident.json"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Server(ThreadingHTTPServer):
        request_queue_size = 128
    server = Server(('127.0.0.1', 0), partial(Handler, directory=str(STATIC_ROOT)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/', payload
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.fixture(scope='module')
def static_server(download_response):
    return download_response[0].rstrip('/')


def test_settings_browses_empty_error_and_records_with_download_and_focus(admin_ui, static_server):
    page, _state, _requests, _held, expect = admin_ui
    page.add_style_tag(url=static_server + "/styles/agent.css")
    response = {"status": 200, "value": {"files": [], "records": [], "truncated": False}}

    def diagnostics(route):
        route.fulfill(status=response["status"], json=response["value"])

    page.route("**/api/app/diagnostics?*", diagnostics)
    page.get_by_role("button", name="설정", exact=True).click()
    page.get_by_role("button", name="오류 기록 보기 →", exact=True).click()
    dialog = page.get_by_role("dialog", name="오류 기록", exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("status")).to_have_text("저장된 오류·복구 기록이 없습니다.")
    expect(page.get_by_role("button", name="오류 기록 닫기", exact=True)).to_be_focused()
    response["status"] = 503
    response["value"] = {"error": "fixture unavailable"}
    dialog.get_by_role("button", name="새로고침", exact=True).click()
    expect(dialog.locator('.request-notice[data-kind="server"]')).to_be_visible()
    with notice_details(page,dialog.locator('.request-notice')) as details:
        expect(details.locator('pre')).to_contain_text("fixture unavailable")
    response["status"] = 200
    response["value"] = {"files": [{"name": "worker.jsonl", "bytes": 200}], "truncated": True,
        "records": [{"at": "2026-11-28T00:00:00Z", "event": "runtime_stalled", "pid": 12,
                     "file": "worker.jsonl", "resources": {"processBytes": 200}}]}
    dialog.get_by_role("button", name="새로고침", exact=True).click()
    summaries = dialog.locator('ol summary')
    expect(summaries).to_contain_text("응답 지연")
    dialog.locator('summary').filter(has_text='파일별 다운로드').click()
    expect(dialog.get_by_role("link", name="worker.jsonl 다운로드", exact=True)).to_have_attribute(
        "href", "/api/app/diagnostics/worker.jsonl/download")
    summaries.click()
    expect(dialog.locator("pre")).to_contain_text('"processBytes": 200')
    page.set_viewport_size({"width": 390, "height": 844})
    assert dialog.bounding_box()["width"] <= 390
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(page.get_by_role("button", name="설정", exact=True)).to_be_focused()


def test_recent_termination_selection_manual_time_copy_download_and_stale_loading(admin_ui, static_server, tmp_path, download_response):
    page, _state, _requests, _held, expect = admin_ui
    page.add_style_tag(url=static_server + '/styles/agent.css')
    page.evaluate("""Object.defineProperty(navigator, 'clipboard', {value: {
      writeText: async text => { window.diagnosticsCopy = text; }
    }});""")
    incidents = [
        {'id': 'exit', 'at': '2026-12-01T12:00:00+00:00', 'kind': 'abnormal_exit', 'timeSource': 'recorded', 'exitCode': 1},
        {'id': 'missing', 'at': '2026-11-30T12:00:15+00:00', 'kind': 'unclean_exit', 'timeSource': 'last_seen'},
    ]
    requests, held = [], []
    hold = {'next': False}

    def value(at):
        moment = datetime.fromisoformat(at.replace('Z', '+00:00'))
        return {'files': [{'name': 'worker.jsonl'}], 'incidents': incidents,
                'window': {'at': at, 'from': (moment - timedelta(minutes=5)).isoformat(),
                           'to': (moment + timedelta(minutes=2)).isoformat(), 'beforeSeconds': 300, 'afterSeconds': 120},
                'records': [{'at': at, 'event': 'worker_checkpoint', 'pid': 7, 'file': 'worker.jsonl'}], 'truncated': False}

    def diagnostics(route):
        query = parse_qs(urlsplit(route.request.url).query)
        requests.append(query)
        at = query.get('at', [incidents[0]['at']])[0]
        if hold['next']:
            hold['next'] = False
            held.append((route, at))
        else:
            route.fulfill(json=value(at))

    page.route(re.compile(r'/api/app/diagnostics\?view=incidents(?:&at=[^&]+)?$'), diagnostics)
    page.get_by_role('button', name='설정', exact=True).click()
    page.get_by_role('button', name='오류 기록 보기 →', exact=True).click()
    dialog = page.get_by_role('dialog', name='오류 기록', exact=True)
    selector = dialog.get_by_label('최근 종료', exact=True)
    expect(selector).to_have_value(incidents[0]['at'])
    expect(dialog.get_by_text('종료 감지 시각', exact=False)).to_be_visible()
    assert page.url == static_server + '/' and 'Lake Task Manager' in page.title()
    _evidence(page, 'diagnostics-desktop.png')
    selector.select_option(incidents[1]['at'])
    expect(dialog.locator('strong')).to_contain_text('마지막 실행 확인 시각')
    expect(dialog.get_by_text('종료 원인은 확인되지 않았습니다.', exact=False)).to_be_visible()
    dialog.get_by_role('button', name='전후 기록 복사', exact=True).click()
    expect(dialog.get_by_role('status')).to_contain_text('복사했습니다')
    copied = json.loads(page.evaluate('window.diagnosticsCopy'))
    assert copied['window']['at'] == incidents[1]['at']
    download_response[1]['value'] = value(incidents[1]['at'])
    page.unroute('**/api/**')
    page.route(re.compile(r'/api/(?!app/diagnostics(?:\?|$))'), lambda route: route.fulfill(json={}))
    with page.expect_download() as download:
        dialog.get_by_role('link', name='전후 기록 다운로드', exact=True).click()
    target = tmp_path / 'incident.json'
    download.value.save_as(target)
    assert json.loads(target.read_text())['window']['at'] == incidents[1]['at']
    # Slow previous selection cannot replace a newer manual time; old rows stay visible.
    hold['next'] = True
    selector.select_option(incidents[0]['at'])
    expect(dialog.locator('ol summary')).to_contain_text('실행 확인')
    expect(dialog.locator('ol time')).to_have_attribute('datetime', incidents[1]['at'])
    dialog.get_by_label('발생 시각', exact=True).fill('2026-12-01T22:30')
    expected_at = page.evaluate("new Date('2026-12-01T22:30').toISOString()")
    dialog.get_by_role('button', name='시각으로 찾기', exact=True).click()
    expect(selector).to_have_value('')
    page.wait_for_function('at => document.querySelector("ol time")?.dateTime === at', arg=expected_at)
    assert requests[-1]['at'][0].startswith('2026-12-01T')
    assert held
    held[0][0].fulfill(json=value(held[0][1]))
    expect(selector).to_have_value('')
    page.set_viewport_size({'width': 390, 'height': 844})
    assert dialog.bounding_box()['width'] <= 390
    _evidence(page, 'diagnostics-mobile.png')
    page.evaluate("""navigator.clipboard.writeText = async () => {throw new Error('denied')};
      document.execCommand = () => false;""")
    dialog.get_by_role('button', name='전후 기록 복사', exact=True).click()
    expect(dialog.get_by_role('status')).to_contain_text('다운로드를 이용해 주세요')
    dialog.get_by_role('button', name='오류 기록 닫기', exact=True).focus()
    page.keyboard.press('Shift+Tab')
    assert page.evaluate('document.activeElement.closest("[role=dialog]") !== null')
    page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(page.get_by_role('button', name='설정', exact=True)).to_be_focused()


def test_expanded_details_reset_when_the_loaded_record_changes(admin_ui, static_server):
    page, _state, _requests, _held, expect = admin_ui
    page.add_style_tag(url=static_server + '/styles/agent.css')
    row = {'at': '2026-12-01T12:00:00Z', 'event': 'worker_checkpoint', 'pid': 7, 'file': 'worker.jsonl'}
    page.route('**/api/app/diagnostics?*', lambda route: route.fulfill(json={'records': [row]}))
    page.get_by_role('button', name='설정', exact=True).click()
    page.get_by_role('button', name='오류 기록 보기 →', exact=True).click()
    dialog = page.get_by_role('dialog', name='오류 기록', exact=True)
    detail = dialog.locator('ol details')
    detail.locator('summary').click()
    expect(detail.locator('pre')).to_contain_text('"pid": 7')
    row['pid'] = 9
    dialog.get_by_role('button', name='새로고침', exact=True).click()
    expect(detail).not_to_have_attribute('open', '')
    detail.locator('summary').click()
    expect(detail.locator('pre')).to_contain_text('"pid": 9')
