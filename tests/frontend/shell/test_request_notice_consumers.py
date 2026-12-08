"""Rendered request failures retain useful data and never replay a mutation."""
import json
import shutil
import subprocess

import pytest

from frontend.shell.test_local_mcp_ui import static_server  # noqa: F401
from support.browser import launch_chromium
from support.paths import STATIC_ROOT
from support.request_notices import notice_details


@pytest.fixture
def notice_ui(static_server):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as playwright:
        browser = launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        # All API implementations are local stubs installed before the real component mounts.
        page.route("**/api/**", lambda route: route.fulfill(json={}))
        page.route(static_server + "/", lambda route: route.fulfill(content_type="text/html", body="""
          <!doctype html><html lang="ko"><head><meta charset="UTF-8">
          <link rel="stylesheet" href="/styles/tokens.css"><link rel="stylesheet" href="/styles/base.css">
          <link rel="stylesheet" href="/styles/components.css"><link rel="stylesheet" href="/styles/wbs.css">
          <link rel="stylesheet" href="/styles/search.css"><link rel="stylesheet" href="/styles/request-notice.css">
          </head><body><div id="app" class="wrap"></div></body></html>"""))
        page.goto(static_server + "/")
        try:
            yield page, pw.expect
            assert not errors, errors
        finally:
            browser.close()


def mount(page, component, setup, props=None):
    page.evaluate("""async ({component, setup, props}) => {
      const {createApp} = await import('/vendor/vue.esm-browser.prod.js');
      const {api} = await import('/lib/api.js');
      const {default: Component} = await import('/components/' + component + '.js');
      await new Function('api', setup)(api);
      window.loginRequests = [];
      window.addEventListener('request-service-login', e => loginRequests.push(e.detail));
      window.vm = createApp(Component, props || {}).mount('#app');
    }""", {"component": component, "setup": setup, "props": props})


def test_wbs_failed_refresh_keeps_plan_and_notice_retries_only_read(notice_ui):
    page, expect = notice_ui
    mount(page, "views/WbsView", """
      window.reads = 0; window.failWbs = false;
      api.wbs = async () => {
        reads++;
        if (failWbs) throw Object.assign(new Error('fixture wbs unavailable'), {status:503});
        return {modules:[], wbs:[{id:'w1',epics:[]}], epics:{},
          timeline:{start:'2026-01-01',end:'2026-12-31'},
          rollup:{modules:[],pmo:{moduleCount:0,wbsCount:1,epicCount:0,
            rawTotalSp:17,rawDoneSp:4,rawMockSp:0,progressPct:23.5}}};
      };
    """)
    expect(page.locator(".kpis .v").first).to_have_text("17")
    page.evaluate("async () => { failWbs = true; await vm.refresh(); }")
    notice = page.locator('.wbs-view .request-notice[data-kind="server"]')
    expect(notice).to_be_visible()
    expect(page.locator(".kpis .v").first).to_have_text("17")
    expect(page.locator(".gantt")).to_be_visible()
    assert page.evaluate("reads") == 2
    page.evaluate("failWbs = false")
    notice.get_by_role("button", name="다시 불러오기", exact=True).click()
    expect(notice).to_have_count(0)
    assert page.evaluate("reads") == 3


def test_search_permission_failure_keeps_other_service_and_never_requests_login(notice_ui):
    page, expect = notice_ui
    mount(page, "ui/SearchOverlay", """
      api.recent = async () => [];
      window.searches = [];
      api.search = async (q, scope, only) => {
        searches.push(only);
        return only === 'jira' ? {jira:{error:'fixture forbidden',status:403,needLogin:true}}
          : only === 'confluence' ? {confluence:{items:[{title:'Retained document',url:'/wiki/fixture',path:[]}]}}
          : {bitbucket:{items:[]}};
      };
    """)
    page.evaluate("vm.q = 'fixture'")
    notice = page.locator('.sr-box > .dialog-notices .request-notice[data-kind="permission"]')
    expect(notice).to_be_visible()
    expect(page.get_by_text("Retained document", exact=True)).to_be_visible()
    expect(notice.get_by_role("button", name="Jira 로그인", exact=True)).to_have_count(0)
    expect(notice.get_by_role("button", name="다시 불러오기", exact=True)).to_have_count(0)
    assert page.evaluate("loginRequests") == []
    assert sorted(page.evaluate("searches")) == ["bitbucket", "confluence", "jira"]


def test_settings_write_failure_keeps_draft_without_mutation_retry(notice_ui):
    page, expect = notice_ui
    mount(page, "ui/CacheSettingsDialog", """
      window.writes = 0;
      api.prefs = async () => ({cachePolicy:{metadataDisplaySeconds:2592000,
        metadataFreshnessSeconds:86400,confluenceBodyRetentionSeconds:2592000,
        displaySeconds:86400,freshnessSeconds:600,resolvedFreshnessSeconds:86400,
        resolvedCommentsFreshnessSeconds:3600}});
      api.setPrefs = async () => { writes++; throw Object.assign(new Error('fixture save unavailable'), {status:503}); };
    """)
    field = page.get_by_role("spinbutton", name="일반 데이터 갱신 간격", exact=True)
    expect(field).to_have_value("10")
    field.fill("12")
    page.get_by_role("button", name="저장", exact=True).click()
    notice = page.locator('.request-notice[data-kind="server"]')
    expect(notice).to_be_visible()
    expect(field).to_have_value("12")
    expect(notice.get_by_role("button", name="다시 불러오기", exact=True)).to_have_count(0)
    with notice_details(page,notice) as details:
        expect(details.locator("pre")).to_contain_text("fixture save unavailable")
    assert page.evaluate("writes") == 1


def test_user_lookup_failure_preserves_loaded_suggestions_and_can_retry(notice_ui):
    page, expect = notice_ui
    mount(page, "ui/UserPickDialog", """
      window.lookupReads = 0; window.failLookup = false;
      api.mentionUsers = async () => {
        lookupReads++;
        if (failLookup) throw Object.assign(new Error('fixture lookup unavailable'), {status:503});
        return [{id:'fixture-person',name:'Fixture Person',display:'Fixture Person (Team)'}];
      };
    """, {"ticket": "DL-1"})
    expect(page.get_by_text("Fixture Person (Team)", exact=True)).to_be_visible()
    page.evaluate("async () => { failLookup = true; vm.q = 'fixture'; await vm.search('fixture'); }")
    notice = page.locator('.up .request-notice[data-kind="server"]')
    expect(notice).to_be_visible()
    expect(page.get_by_text("Fixture Person (Team)", exact=True)).to_be_visible()
    page.evaluate("failLookup = false")
    notice.get_by_role("button", name="다시 불러오기", exact=True).click()
    expect(notice).to_have_count(0)
    assert page.evaluate("lookupReads") == 3


def test_confluence_publish_keeps_failure_metadata_and_durable_attempt():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the Confluence adapter regression")
    script = r"""
      import assert from 'node:assert/strict';
      globalThis.window={addEventListener(){},removeEventListener(){},dispatchEvent(){}};
      const {api}=await import(STATIC+'/lib/api.js');
      const {default:Composer}=await import(STATIC+'/components/ui/ConfluenceComposer.js');
      const run={startedAt:Date.now(),payload:{mutation_id:'durable-attempt',title:'Kept draft'},page:null,assets:[]};
      const vm={run,busy:false,editingPage:null,persist:async()=>{}};
      const failure=Object.assign(new Error('response lost'),{status:503,uncertain:true,reason:'request_timeout'});
      let writes=0;api.confluenceCreate=async()=>{writes++;throw failure;};
      await assert.rejects(()=>Composer.methods.publishDocument.call(vm,{html:'',files:[]}),error=>{
        assert.equal(error.status,503);assert.equal(error.uncertain,true);
        assert.equal(error.reason,'request_timeout');assert.equal(error.service,'confluence');
        return true;
      });
      assert.equal(writes,1);assert.equal(vm.run,run);assert.equal(vm.run.payload.mutation_id,'durable-attempt');
      assert.equal(vm.busy,false);
    """.replace("STATIC", json.dumps(STATIC_ROOT.as_uri()))
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_inline_field_failure_remains_visible_after_picker_closes(notice_ui):
    page, expect = notice_ui
    mount(page, 'ui/FieldEdit', """
      api.options = async () => ['High', 'Low'];
      window.fieldWrites = 0;
      api.updateFields = async () => {fieldWrites++; throw Object.assign(new Error('fixture failed write'),{status:503});};
    """, {'ticket':'DL-1','field':'priority','value':'Low','meta':{'required':True,'allowedValues':[{'name':'High'},{'name':'Low'}]}})
    page.get_by_role('button', name='Low', exact=True).click()
    page.locator('.fe-pop .fe-i').filter(has_text='High').click()
    notice = page.locator('.request-notice[data-kind=server]')
    expect(notice).to_be_visible()
    expect(page.locator('.fe-pop')).to_have_count(0)
    expect(page.get_by_role('button', name='Low', exact=True)).to_be_visible()
    expect(notice.get_by_role('button', name='다시 불러오기')).to_have_count(0)
    assert page.evaluate('fieldWrites') == 1


def test_partial_task_stream_releases_busy_state_and_never_blocks_explicit_login(notice_ui):
    page, expect = notice_ui
    page.on('console', lambda message: print(message.text) if message.type == 'error' else None)
    mount(page, 'views/MyTasksView', """
      api.me = async () => ({modules:[],allModules:[]});
      api.myTasksStream = async (params, publish) => {
        publish({type:'snapshot',contract:'task-snapshot.v1',requestToken:params.requestToken,sequence:1,
          model:{groups:[],epics:[],counts:{total:0,overdue:0,today:0,week:0,done:0}},done:true,
          completedLeaves:[{axis:'todo',status:'error',error:{kind:'auth'}}],
          partialErrors:[{kind:'auth',message:'fixture partial auth'}]});
        await new Promise(resolve => {window.finishTaskStream=resolve;});
      };
    """)
    notice = page.locator('.mytasks .request-notice[data-kind=auth]')
    expect(notice).to_be_visible()
    expect(notice).to_have_attribute('aria-busy', 'true')
    expect(notice.get_by_role('button', name='Jira 로그인')).to_be_enabled()
    page.evaluate('finishTaskStream()')
    expect(notice).to_have_attribute('aria-busy', 'false')
    notice.get_by_role('button', name='Jira 로그인').click()
    assert page.evaluate('loginRequests') == [{'service':'jira'}]
