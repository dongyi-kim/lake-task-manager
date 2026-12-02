"""Focused progress and polling regressions; no Jira or running app required."""
import json
import shutil
import subprocess

import pytest

from support.paths import REPO_ROOT


def run_node(script):
    node = shutil.which("node")
    bundled = REPO_ROOT.parent / ".venv/Lib/site-packages/playwright/driver/node.exe"
    if not node and bundled.is_file():
        node = str(bundled)
    if not node:
        pytest.skip("Node.js is not installed")
    result = subprocess.run(
        [node, "--input-type=module", "-e", script.replace("STATIC", json.dumps((REPO_ROOT / "app/static").as_uri()))],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_progress_preserves_unknown_totals_and_history_drops_heavy_evidence():
    run_node(r'''
      import assert from 'node:assert/strict';
      const {trackingProgress, trackingRunMetadata}=await import(STATIC+'/components/trackingProgressModel.js');
      const unknown=trackingProgress({status:'running',progress:{stage:'discovery',processed:120,total:null},metrics:{elapsedMs:65000}});
      assert.equal(unknown.determinate,false);assert.equal(unknown.count,'120개 확인');
      assert.equal(unknown.elapsed,'1분 5초');assert.equal(unknown.label,'대상 검색');
      const known=trackingProgress({status:'running',progress:{stage:'analysis',processed:3,total:10}});
      assert.equal(known.determinate,true);assert.equal(known.processed,3);assert.equal(known.total,10);
      assert.equal(known.count,'3 / 10개');assert.ok(!known.count.includes('%'));
      assert.equal(trackingProgress({status:'running',progress:{processed:12,total:10}}).determinate,false);
      assert.equal(trackingProgress({status:'paused'}).label,'일시 중단');
      assert.equal(trackingProgress({status:'queued'}).determinate,false);
      const metadata=trackingRunMetadata({id:'r',status:'running',issues:[{key:'L-1'}],events:[{}],tree:[{}],errors:Array(20).fill({message:'x'}),coverage:{issuesTotal:4,missing:Array(200).fill({})}});
      assert.equal(metadata.issues,undefined);assert.equal(metadata.events,undefined);assert.equal(metadata.tree,undefined);
      assert.equal(metadata.coverage.missing,undefined);assert.equal(metadata.errors.length,5);
    ''')


def test_status_polls_keep_report_identity_reject_stale_reads_and_load_complete_once():
    run_node(r'''
      import assert from 'node:assert/strict';
      globalThis.window={addEventListener(){},removeEventListener(){},dispatchEvent(){}};
      const {default:view}=await import(STATIC+'/components/tracking-view.js');
      const {api}=await import(STATIC+'/lib/api.js');
      const vm=view.data();
      for(const [key,fn]of Object.entries(view.methods))vm[key]=fn.bind(vm);
      for(const [key,fn]of Object.entries(view.computed))Object.defineProperty(vm,key,{get:()=>fn.call(vm)});
      vm._epoch=0;vm.active=true;vm.$nextTick=()=>{};
      const report={id:'old',status:'complete',request:{},coverage:{complete:true},issues:[],events:[],tree:[]};
      vm.run=report;vm.collectionState={id:'new',status:'running',progress:{stage:'analysis',processed:1,total:4}};
      let resolve,calls=[];
      api.raw=(path,options)=>{calls.push([path,options]);return new Promise(done=>resolve=done)};
      const first=vm.pollStatus();await vm.pollStatus();assert.equal(calls.length,1);
      resolve({...vm.collectionState,progress:{stage:'analysis',processed:2,total:4}});await first;
      assert.equal(vm.run,report);assert.equal(vm.collectionState.progress.processed,2);vm.stopPoll();
      const stale=vm.pollStatus();vm._epoch++;vm.stopPoll();
      resolve({id:'new',status:'complete'});await stale;assert.equal(vm.collectionState.status,'running');
      let fullReads=0;
      api.raw=async(path)=>{
        if(path.endsWith('/status'))return {id:'new',status:'complete',resultRevision:2};
        fullReads++;return {...report,id:'new'};
      };
      await vm.pollStatus();await vm.pollStatus();assert.equal(fullReads,1);assert.equal(vm.run.id,'new');
      // An automatic resource pause does not force a heavy report read.
      vm.collectionState={id:'paused',status:'running'};
      api.raw=async()=>({id:'paused',status:'paused',progress:{stage:'analysis'}});
      await vm.pollStatus();assert.equal(vm.run.id,'new');assert.equal(vm.collectionState.status,'paused');
      vm.collectionState.errors=[{reason:'TrackingLimitReached'}];assert.equal(vm.canResume,false);
      vm.collectionState.errors=[{reason:'CollectionPressure'}];assert.equal(vm.canResume,true);
      vm.active=false;vm.stopPoll();
      const {compile}=await import(STATIC+'/vendor/vue.esm-browser.prod.js');
      assert.equal(typeof compile(view.template,{decodeEntities:raw=>raw,onError(error){throw error}}),'function');
    ''')


def test_status_polling_recovers_after_errors_without_manual_refresh():
    run_node(r'''
      import assert from 'node:assert/strict';
      globalThis.window={addEventListener(){},removeEventListener(){},dispatchEvent(){}};
      const {default:view}=await import(STATIC+'/components/tracking-view.js');
      const {api}=await import(STATIC+'/lib/api.js');
      const {trackingProgress,trackingRunMetadata}=await import(STATIC+'/components/trackingProgressModel.js');
      const vm=view.data();
      for(const [key,fn]of Object.entries(view.methods))vm[key]=fn.bind(vm);
      for(const [key,fn]of Object.entries(view.computed))Object.defineProperty(vm,key,{get:()=>fn.call(vm)});
      vm._epoch=0;vm.active=true;vm.collectionState={id:'r',status:'running'};
      let scheduled=null, failures=2;
      globalThis.setTimeout=(fn,delay)=>{scheduled={fn,delay};return 1};
      globalThis.clearTimeout=()=>{scheduled=null};
      api.raw=async()=>{if(failures-->0)throw new Error('offline');return {id:'r',status:'running',progress:{stage:'analysis',processed:2,total:3}}};
      await vm.pollStatus();assert.ok(scheduled,'a failed poll must automatically schedule another');
      assert.ok(vm.pollError);const firstDelay=scheduled.delay;
      await scheduled.fn();assert.ok(scheduled.delay>=firstDelay);
      await scheduled.fn();assert.equal(vm.collectionState.progress.processed,2);assert.equal(vm.pollError,'');
      const run={id:'r',status:'running',retry:{attempt:4,reason:'SessionExpired',needLogin:true,nextAttemptAt:'2026-12-02T00:00:00Z'}};
      assert.equal(trackingRunMetadata(run).retry.attempt,4);
      const progress=trackingProgress(run);assert.equal(progress.active,true);
      assert.match(progress.label,/재시도/);assert.match(progress.message,/4/);
      vm.active=false;vm.stopPoll();
    ''')


def test_new_query_is_accepted_while_collecting_and_completed_result_read_retries():
    run_node(r'''
      import assert from 'node:assert/strict';
      globalThis.window={addEventListener(){},removeEventListener(){},dispatchEvent(){}};
      const {default:view}=await import(STATIC+'/components/tracking-view.js');
      const {api}=await import(STATIC+'/lib/api.js');
      const vm=view.data();
      for(const [key,fn]of Object.entries(view.methods))vm[key]=fn.bind(vm);
      for(const [key,fn]of Object.entries(view.computed))Object.defineProperty(vm,key,{get:()=>fn.call(vm)});
      vm._epoch=0;vm.active=true;vm.optionsLoaded=true;vm.startDate='2026-11-01';vm.endDate='2026-11-30';vm.$nextTick=()=>{};
      vm.collectionState={id:'old',status:'running'};
      let scheduled=null,posts=0;
      globalThis.setTimeout=(fn,delay)=>{scheduled={fn,delay};return 1};globalThis.clearTimeout=()=>{scheduled=null};
      api.raw=async()=>{posts++;return {id:'new',status:'queued'}};
      await vm.collect();assert.equal(posts,1);assert.equal(vm.collectionState.id,'new');
      vm.collectionState={id:'new',status:'complete'};let failures=1,fullReads=0;
      api.raw=async(path)=>{
        if(path.endsWith('/status'))return {id:'new',status:'complete'};
        fullReads++;if(failures-->0)throw new Error('temporary report failure');
        return {id:'new',status:'complete',request:{},issues:[],events:[],tree:[],coverage:{complete:true}};
      };
      await vm.pollStatus();assert.ok(scheduled,'failed result delivery must retry automatically');
      await scheduled.fn();assert.equal(fullReads,2);assert.equal(vm._finalLoadedId,'new');assert.equal(vm.error,'');
      assert.equal(scheduled,null);vm.active=false;vm.stopPoll();
    ''')
