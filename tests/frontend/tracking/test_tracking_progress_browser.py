"""Render the production progress header without a backend or Jira connection."""
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from support.browser import launch_chromium
from support.paths import REPO_ROOT


def test_progress_uses_real_stage_counts_and_preserves_recovery_actions():
    playwright = pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect

    static = (REPO_ROOT / "app/static").resolve()
    html = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
      <link rel="stylesheet" href="/styles/tracking-reference.css">
      <style>body{margin:0}.tracking-reference{margin:0;height:100vh;min-height:0}</style>
      </head><body><div id="app"></div><script type="module">
      import {createApp} from '/vendor/vue.esm-browser.prod.js';
      import TrackingView from '/components/tracking-view.js';
      createApp({...TrackingView,mounted(){
        this._epoch=0;this.active=false;this.optionsLoaded=true;
        this.adoptStatus({id:'r',status:'running',request:{startDate:'2026-01-01',endDate:'2026-11-29'},
          progress:{stage:'discovery',processed:120,total:null},metrics:{elapsedMs:65000,restRequests:8}});
        window.vm=this;
      }}).mount('#app');
      </script></body></html>'''
    errors = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
            return
        asset = (static / path.lstrip("/")).resolve()
        if asset.is_relative_to(static) and asset.is_file():
            content_type = "text/javascript" if asset.suffix == ".js" else mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
            route.fulfill(content_type=content_type, body=asset.read_bytes())
        else:
            route.fulfill(status=404)

    with playwright.sync_playwright() as driver:
        browser = launch_chromium(driver)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", respond)
            page.goto("http://tracking-progress.test/")
            progress = page.locator("progress.rf-collection-progress")
            expect(progress).to_have_count(1)
            assert progress.get_attribute("value") is None
            expect(page.locator(".rf-collection-stage")).to_have_text("대상 검색120개 확인")
            expect(page.get_by_role("button", name="수집 취소", exact=True)).to_be_enabled()
            page.evaluate("vm.adoptStatus({...vm.collectionState,progress:{stage:'analysis',processed:3,total:10}})")
            expect(progress).to_have_attribute("value", "3")
            expect(progress).to_have_attribute("max", "10")
            expect(page.locator(".rf-collection-stage")).to_have_text("활동 이력 분석3 / 10개")
            page.evaluate("vm.startDate='2026-01-01';vm.endDate='2026-11-29';vm.adoptStatus({...vm.collectionState,retry:{attempt:4,reason:'SessionExpired',needLogin:true,nextAttemptAt:'2026-12-02T00:00:00Z'}})")
            expect(page.locator('.rf-collection-stage')).to_contain_text('자동 재시도 대기')
            expect(page.get_by_role('button', name='새 조회 추가', exact=True)).to_be_enabled()
            expect(page.get_by_text('인증 복구를 기다리고 있습니다.', exact=False)).to_be_visible()
            assert "%" not in page.locator(".rf-collection").inner_text()
            assert page.locator(".rf-collection").evaluate("element=>element.scrollWidth<=element.clientWidth")
            evidence = os.environ.get("LTM_QA_DIR")
            if evidence:
                page.screenshot(path=str(Path(evidence) / "tracking-progress-desktop.png"))
                page.set_viewport_size({"width": 720, "height": 800})
                expect(page.locator(".rf-collection-stage")).to_be_visible()
                assert page.locator(".rf-collection").evaluate("element=>element.scrollWidth<=element.clientWidth")
                page.screenshot(path=str(Path(evidence) / "tracking-progress-narrow.png"))
            page.evaluate("vm.adoptStatus({...vm.collectionState,status:'paused',errors:[{message:'메모리 여유를 확보한 뒤 이어서 수집해 주세요.'}]})")
            expect(progress).to_have_count(0)
            expect(page.get_by_role("button", name="이어서 수집", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="저장 결과 열기", exact=True)).to_be_visible()
            expect(page.get_by_text("메모리 여유를 확보한 뒤 이어서 수집해 주세요.", exact=True)).to_be_visible()
            page.evaluate("vm.pollError='서버 응답을 확인하지 못했습니다.'")
            expect(page.get_by_role("button", name="지금 확인", exact=True)).to_be_visible()
            expect(page.get_by_text("상태 연결을 자동으로 다시 확인합니다.", exact=False)).to_be_visible()
            assert errors == []
        finally:
            browser.close()
