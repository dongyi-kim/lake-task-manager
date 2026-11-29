"""Large saved evidence keeps complete totals without mounting an unbounded DOM."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from support.paths import REPO_ROOT
from test_tracking_reference_panels import panels_browser


def test_comment_preview_is_utf8_bounded_and_does_not_mutate_saved_evidence():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed")
    module = (REPO_ROOT / "app/static/components/tracking-comment.js").as_uri()
    result = subprocess.run([node, "--input-type=module", "-e", """
      import assert from 'node:assert/strict';
      const {default:component,commentPresentation}=await import(MODULE);
      for (const event of [
        {kind:'comment',body:'x'.repeat(100000),bodyHtml:'<p>'+('x'.repeat(100000))+'</p>'},
        {kind:'comment',body:'가'.repeat(30000),bodyHtml:'<p>short</p>'},
        {kind:'comment',body:'kept evidence',bodyText:'server preview',bodyHtml:'<p>safe</p>',bodyPreview:true},
      ]) {
        const before=JSON.stringify(event), view=commentPresentation(event);
        assert.equal(view.limited,true);
        assert.equal(view.html,'');
        assert.ok(view.text.length<=4096);
        assert.equal(JSON.stringify(event),before);
      }
      assert.deepEqual(commentPresentation({kind:'comment',bodyHtml:'<p>Ready</p>',bodyText:'Ready'}),
        {limited:false,html:'<p>Ready</p>',text:'Ready'});
      // Geometry measurement must inspect only a prefix, including one text node
      // with a huge line-rectangle list from a legacy saved document.
      let ranges=0,rectReads=0,nodes=0;
      const textNode={textContent:'x'.repeat(1000000)};
      const fragments=new Proxy({length:100000},{get(target,key){
        if(key==='length')return target.length;
        assert.ok(Number(key)<100,'measurement walked the full line list');
        rectReads++;return {top:Number(key)*20,bottom:Number(key)*20+20,width:100,height:20};
      }});
      globalThis.NodeFilter={SHOW_TEXT:4,SHOW_ELEMENT:1};
      globalThis.getComputedStyle=()=>({lineHeight:'20px'});
      globalThis.document={
        createTreeWalker(_body,kind){return {currentNode:textNode,nextNode(){
          if(kind===1)return false;
          nodes++;assert.ok(nodes<100,'measurement walked too many nodes');return true;
        }}},
        createRange(){return {setStart(){},setEnd(_node,end){ranges++;assert.ok(end<=1024)},getClientRects:()=>fragments}},
      };
      const state={...component.data(),$refs:{body:{getBoundingClientRect:()=>({width:400,top:0})}},
        $nextTick:fn=>fn(),updateFocusability(){}};
      component.methods.measure.call(state);
      assert.equal(state.foldable,true);
      assert.ok(ranges>0&&rectReads>0&&rectReads<100);
    """.replace("MODULE", json.dumps(module))], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr


def test_detail_pages_full_evidence_and_focuses_saved_event_without_mounting_huge_html(panels_browser):
    from playwright.sync_api import expect

    page, errors = panels_browser
    page.evaluate(r"""() => {
      vm.run.events=Array.from({length:205},(_,i)=>({id:'large-'+i,issueKey:'T-1',kind:'comment',
        date:new Date(Date.UTC(2026,10,13,1,0,i)).toISOString(),actorName:'Local author',
        body:'preserved-'+i,bodyText:'Saved comment '+i,bodyHtml:'<p>Saved comment '+i+'</p>'}));
      const latest=vm.run.events[204];
      latest.body='line\n'.repeat(50000)+'raw-tail-preserved';
      latest.bodyHtml='<p>'+('line<br>'.repeat(50000))+'giant-html-tail</p>';
      latest.bodyText='line\n'.repeat(50000)+'plain-tail-preserved';
    }""")
    expect(page.locator('.tp-event')).to_have_count(50)
    expect(page.locator('.tp-source-note')).to_contain_text('업무 전체 근거 205건')
    expect(page.locator('.tp-source-note')).to_contain_text('댓글·수정 205건')
    preview = page.locator('[data-event-id="large-204"] .tr-comment')
    expect(preview.locator('.tkt-desc')).to_have_count(0)
    assert len(preview.inner_text()) < 5000
    expect(preview).to_contain_text('긴 댓글의 일부만 표시')
    preview.get_by_role('button', name='원본 티켓에서 전체 댓글 보기', exact=True).click()
    assert page.evaluate('vm.ticket') == 'T-1'
    assert page.evaluate('vm.run.events[204].body.endsWith("raw-tail-preserved")')
    assert page.evaluate('vm.run.events[204].bodyHtml.includes("giant-html-tail")')
    if directory := os.environ.get("LTM_QA_DIR"):
        target = Path(directory).resolve()
        assert not target.is_relative_to(REPO_ROOT.resolve()), "QA artifacts must stay outside the repository"
        target.mkdir(parents=True, exist_ok=True)
        for width in (1280, 390):
            page.set_viewport_size({"width": width, "height": 900})
            page.screenshot(path=str(target / f"tracking-evidence-{width}.png"), full_page=True)
        page.set_viewport_size({"width": 1440, "height": 950})

    page.get_by_role('button', name='다음 근거', exact=True).click()
    expect(page.locator('.tp-event')).to_have_count(50)
    expect(page.locator('[data-event-id="large-204"]')).to_have_count(0)
    page.evaluate("vm.focused='large-0'")
    expect(page.locator('.tp-event[data-event-id="large-0"].is-selected')).to_have_count(1)
    expect(page.locator('.tp-event')).to_have_count(5)
    expect(page.get_by_role('button', name='다음 근거', exact=True)).to_be_disabled()
    page.get_by_role('button', name='이전 근거', exact=True).click()
    expect(page.locator('.tp-event')).to_have_count(50)

    # A server-supplied preview marker also suppresses otherwise-small rich HTML.
    page.evaluate("""() => {
      vm.run.events=[{id:'server-preview',issueKey:'T-1',kind:'comment',date:'2026-11-13T01:00:00Z',
        body:'full durable body',bodyText:'Bounded server preview',bodyHtml:'<p>must-not-mount</p>',bodyPreview:true}];
      vm.focused='server-preview';
    }""")
    expect(page.locator('.tp-event')).to_have_count(1)
    expect(page.locator('.tr-comment .tkt-desc')).to_have_count(0)
    expect(page.locator('.tr-comment-plain')).to_have_text('Bounded server preview')
    page.evaluate("""() => {
      vm.run.events.push({id:'large-change',issueKey:'T-1',kind:'fieldChanged',field:'description',
        date:'2026-11-14T01:00:00Z',from:'before',to:'D'.repeat(100000)+'description-tail-preserved'});
      vm.focused='large-change';
    }""")
    change = page.locator('[data-event-id="large-change"]')
    expect(change).to_contain_text('긴 변경 내용의 일부만 표시')
    assert len(change.locator('.tp-event-change strong').inner_text()) == 4097
    change.get_by_role('button', name='원본 티켓에서 전체 변경 보기', exact=True).click()
    assert page.evaluate('vm.ticket') == 'T-1'
    assert page.evaluate('vm.run.events[1].to.endsWith("description-tail-preserved")')
    assert not errors
