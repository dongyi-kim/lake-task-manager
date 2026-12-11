"""Real frontend transport with controlled fetch responses; no Jira delay or browser required."""
import json
import shutil
import subprocess

import pytest

from support.paths import STATIC_ROOT, REPO_ROOT


SCENARIOS = {
    "refresh_auth_rejection_does_not_pin_the_recovery_connection": r"""
      const ctl=new AbortController();let probes=0,refreshes=0;
      globalThis.fetch=async path=>{
        if(path.includes('/auth/probe')){probes++;return json({ok:true});}
        refreshes++;return refreshes===1?rejected():json({ok:true});
      };
      const result=api.raw('/api/refresh',{method:'POST',signal:ctl.signal}).catch(e=>e);
      try{
        await until(()=>probes===1);assert.deepEqual(await result,{ok:true});
        assert.equal(probes,1);assert.equal(refreshes,2);
      }finally{ctl.abort();}
    """,
    "quit_and_restart_bypass_stuck_login_and_resume_preempted_auth": r"""
      const login=deferred(),probe=deferred();const calls=[];let probes=0;
      globalThis.fetch=(path,options)=>{
        calls.push(path);
        if(path==='/api/login')return login.promise;
        if(path.includes('/auth/probe')){
          probes++;
          return new Promise((resolve,reject)=>{
            options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
            probe.promise.then(resolve,reject);
          });
        }
        return Promise.resolve(json({ok:true,action:path.includes('quit')?'quit':'restart'}));
      };
      const signingIn=api.login(),renewing=api.recoverAuth();
      try{
        await until(()=>calls.includes('/api/login')&&probes===1);
        const restart=api.updateRestart(),quit=api.raw('/api/app/quit',{method:'POST'});
        await until(()=>calls.includes('/api/app/quit')&&calls.includes('/api/app/update-restart'));
        assert.equal((await restart).action,'restart');assert.equal((await quit).action,'quit');
        assert.equal(calls.filter(path=>path==='/api/login').length,1);
        probe.resolve(json({ok:true}));assert.equal((await renewing).ok,true);
      }finally{login.resolve(json({ok:true,pending:true}));probe.resolve(json({ok:true}));await signingIn;}
    """,
    "idle_pending_probe_joins_recovery_without_another_activity": r"""
      const {installAuthActivityProbe}=await import(ACTIVITY);
      globalThis.document=new EventTarget(); document.visibilityState='visible';
      let clock=0,activityProbes=0,forcedProbes=0;
      const renewal=deferred();
      globalThis.fetch=async path=>{
        if(path==='/api/auth/probe') return json(++activityProbes===1?{ok:true}:{ok:false,pending:true});
        if(path.includes('/api/auth/probe?recover=1')){forcedProbes++;return renewal.promise;}
        return json({ok:true});
      };
      const stop=installAuthActivityProbe(api,{now:()=>clock});
      try{
        await until(()=>activityProbes===1);await new Promise(r=>setImmediate(r));
        clock=3*60*60*1000;window.dispatchEvent(new Event('focus'));
        await until(()=>forcedProbes===1);
        renewal.resolve(json({ok:true,recovered:true}));
        await until(()=>events.includes('auth-ok'));
        assert.equal(activityProbes,2);assert.equal(forcedProbes,1);assert.equal(logins(),0);
      }finally{stop();renewal.resolve(json({ok:true}));}
    """,
    "idle_degraded_probe_keeps_recovering_without_refresh": r"""
      const {installAuthActivityProbe}=await import(ACTIVITY);
      globalThis.document=new EventTarget(); document.visibilityState='visible';
      let clock=0,activityProbes=0,forcedProbes=0;
      const renewal=deferred();
      globalThis.fetch=async path=>{
        if(path==='/api/auth/probe') return json(++activityProbes===1?{ok:true}:{ok:false,mode:'degraded'});
        if(path.includes('/api/auth/probe?recover=1')){forcedProbes++;return renewal.promise;}
        return json({ok:true});
      };
      const stop=installAuthActivityProbe(api,{now:()=>clock});
      try{
        await until(()=>activityProbes===1);await new Promise(r=>setImmediate(r));
        clock=3*60*60*1000;document.dispatchEvent(new Event('pointerdown'));
        await until(()=>forcedProbes===1);
        renewal.resolve(json({ok:true}));await until(()=>events.includes('auth-ok'));
        assert.equal(activityProbes,2);assert.equal(forcedProbes,1);assert.equal(logins(),0);
      }finally{stop();renewal.resolve(json({ok:true}));}
    """,
    "idle_search_partial_failure_and_page_reads_share_recovery": r"""
      const renewal=deferred(),searches=[],reads=new Map();let ready=false,probes=0,refreshes=0;
      globalThis.fetch=async path=>{
        if(path.includes('/auth/probe')){probes++;return renewal.promise;}
        if(path==='/api/refresh'){refreshes++;return json({ok:true});}
        if(path.startsWith('/api/search?')){
          searches.push(path);
          return json({jira:ready?{items:[{key:'DL-1',title:'recovered ticket'}]}:
            {items:[],error:'session expired',needLogin:true},
            confluence:{items:[{title:'retained document'}]},bitbucket:{items:[]}});
        }
        reads.set(path,(reads.get(path)||0)+1);
        return ready?json({key:path}):rejected();
      };
      const search=api.search('DL-1','scoped');
      const pages=Promise.all(['/api/wbs','/api/vit','/api/ticket/DL-1'].map(path=>api.raw(path)));
      await until(()=>probes===1);ready=true;renewal.resolve(json({ok:true,recovered:true}));
      const result=await search;await pages;
      assert.deepEqual(result.jira.items,[{key:'DL-1',title:'recovered ticket'}]);
      assert.deepEqual(result.confluence.items,[{title:'retained document'}]);
      assert.equal(searches.length,2);
      assert.equal(new URL('http://local'+searches[1]).searchParams.get('only'),'jira');
      assert.equal(probes,1);assert.equal(refreshes,0);assert.equal(logins(),0);
      assert.ok([...reads.values()].every(n=>n===2));
    """,
    "verified_login_supersedes_a_stuck_silent_probe_and_unblocks_refresh": r"""
      let ready=false,probes=0;
      globalThis.fetch=(path,options)=>{
        if(path.includes('/auth/probe')){
          probes++;
          return new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true}));
        }
        return Promise.resolve(ready?json({ok:true}):rejected());
      };
      const pending=api.raw('/accepted');await until(()=>probes===1);
      ready=true;window.dispatchEvent(new CustomEvent('auth-ok'));
      assert.deepEqual(await pending,{ok:true});
      await api.refresh();assert.equal(probes,1);
    """,
    "refresh_intent_waits_for_pending_auth_and_runs_once": r"""
      const {default:Refresh}=await import(REFRESH);
      let ready=false,probes=0,refreshes=0;
      globalThis.fetch=async path=>{
        if(path.includes('/auth/probe')){probes++;return json({ok:ready,pending:!ready});}
        if(path==='/api/refresh')refreshes++;
        return json({ok:true});
      };
      const button=Object.assign(Refresh.data(),Refresh.methods);
      Refresh.mounted.call(button);
      try{
        const intent=button.go();await until(()=>probes===1);
        await new Promise(r=>setImmediate(r));
        assert.equal(button.busy,true);assert.equal(refreshes,0);
        await button.go(); // another click joins the accepted refresh
        ready=true;window.dispatchEvent(new CustomEvent('auth-ok'));
        await intent;await until(()=>!button.busy);
        assert.equal(refreshes,1);assert.equal(probes,1);
      }finally{Refresh.unmounted.call(button);}
    """,
    "pending_reads_resume_after_manual_auth_without_another_click": r"""
      let ready=false,probes=0,reads=0,finished=false;
      globalThis.fetch=async path=>{
        if(path.includes('/auth/probe')){probes++;return json({ok:false,pending:true});}
        reads++;return ready?json({ok:true}):rejected();
      };
      const request=api.raw('/retained').then(value=>{finished=true;return value;});
      await until(()=>probes===1);await new Promise(r=>setImmediate(r));
      assert.equal(finished,false);assert.equal(reads,1);assert.equal(logins(),0);
      ready=true;window.dispatchEvent(new CustomEvent('auth-ok'));
      assert.deepEqual(await request,{ok:true});assert.equal(reads,2);assert.equal(probes,1);
    """,
    "auth_wait_does_not_consume_network_timeout_and_is_cancellable": r"""
      let ready=false,probes=0;
      globalThis.fetch=async path=>{
        if(path.includes('/auth/probe')){probes++;return json({ok:false,needLogin:true});}
        return ready?json({ok:true}):rejected();
      };
      const ctl=new AbortController();
      const cancelled=api.raw('/cancel-wait',{signal:ctl.signal,timeoutMs:30}).catch(e=>e);
      const retained=api.raw('/retained',{timeoutMs:30});
      await until(()=>probes===1);await new Promise(r=>setTimeout(r,60));
      ctl.abort();assert.equal((await cancelled).name,'AbortError');
      ready=true;window.dispatchEvent(new CustomEvent('auth-ok'));
      assert.deepEqual(await retained,{ok:true});assert.equal(logins(),1);
    """,
    "priority_controls_survive_held_data_writes_and_auth_waiting_controls": r"""
      const data=deferred(),probe=deferred(),calls=[];const counts=new Map();
      globalThis.fetch=async(path,options={})=>{
        calls.push(path);counts.set(path,(counts.get(path)||0)+1);
        if(path.startsWith('/api/auth/probe'))return probe.promise;
        if(path.startsWith('/api/tracking/'))return counts.get(path)===1?rejected():json({ok:true});
        if(path.startsWith('/held')){await data.promise;return json({ok:true});}
        return json({ok:true,pending:true,action:path.includes('quit')?'quit':'restart'});
      };
      const work=[...Array.from({length:6},(_,i)=>api.raw('/held-read-'+i)),
        ...Array.from({length:2},(_,i)=>api.raw('/held-write-'+i,{method:'POST',mutation:true})),
        api.raw('/api/tracking/runs/a/status'),api.raw('/api/tracking/runs/b/status')];
      try{
        await until(()=>calls.some(p=>p.startsWith('/api/auth/probe')));
        const management=Promise.all([api.login(),api.updateRestart(),api.raw('/api/app/quit',{method:'POST'})]);
        await until(()=>calls.includes('/api/login')&&calls.includes('/api/app/update-restart')&&calls.includes('/api/app/quit'));
        await management;
        // A safe probe may be preempted and resumed so explicit lifecycle actions
        // never wait behind login/auth. The actions themselves are never replayed.
        assert.ok(calls.filter(p=>p.startsWith('/api/auth/probe')).length<=2);
        for(const path of ['/api/login','/api/app/update-restart','/api/app/quit'])
          assert.equal(calls.filter(p=>p===path).length,1);
      }finally{data.resolve();probe.resolve(json({ok:true}));await Promise.allSettled(work);}
    """,
    "tracking_status_and_history_recover_with_both_control_permits_held": r"""
      const expired=deferred(),probe=deferred(); const calls=new Map(); let probes=0;
      globalThis.fetch=async path=>{
        if(path.startsWith('/api/auth/probe')) {probes++;return probe.promise;}
        calls.set(path,(calls.get(path)||0)+1);
        if(calls.get(path)===1) {await expired.promise;return rejected();}
        return json({key:path});
      };
      const status='/api/tracking/runs/r/status',history='/api/tracking/runs?view=status';
      const pending=Promise.all([api.raw(status),api.raw(history)]);
      await until(()=>calls.size===2);expired.resolve();
      await until(()=>probes===1); // Cannot wait for either owning request to release its permit.
      probe.resolve(json({ok:true,recovered:true}));
      assert.deepEqual(await pending,[{key:status},{key:history}]);
      assert.equal(calls.get(status),2);assert.equal(calls.get(history),2);
      assert.equal(probes,1);assert.equal(logins(),0);
      assert.equal(events.filter(kind=>kind==='auth-ok').length,1);
    """,
    "tracking_status_and_cancel_recover_without_replaying_cancel": r"""
      const expired=deferred(),probe=deferred(); const calls=new Map(); let probes=0;
      globalThis.fetch=async path=>{
        if(path.startsWith('/api/auth/probe')) {probes++;return probe.promise;}
        calls.set(path,(calls.get(path)||0)+1);
        if(calls.get(path)===1) {await expired.promise;return rejected();}
        return json({key:path});
      };
      const status='/api/tracking/runs/r/status',cancel='/api/tracking/runs/r/cancel?view=status';
      const pending=Promise.allSettled([api.raw(status),api.raw(cancel,{method:'POST',mutation:true})]);
      await until(()=>calls.size===2);expired.resolve();
      await until(()=>probes===1);probe.resolve(json({ok:true,recovered:true}));
      const [read,write]=await pending;
      assert.equal(read.status,'fulfilled');assert.deepEqual(read.value,{key:status});
      assert.equal(write.status,'rejected');assert.equal(write.reason.authRecovered,true);
      assert.equal(write.reason.uncertain,false);assert.equal(write.reason.needLogin,false);
      assert.equal(calls.get(status),2);assert.equal(calls.get(cancel),1);
      assert.equal(probes,1);assert.equal(logins(),0);
    """,
    "concurrent_and_late_401_share_one_silent_probe": r"""
      const probe=deferred(), late=deferred(); let probes=0, reads=0, ready=false;
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return probe.promise;}
        reads++;
        if(path==='/late' && reads===2) return late.promise;
        return ready ? json({key:path}) : rejected();
      };
      const first=api.raw('/first'), delayed=api.raw('/late'), third=api.raw('/third');
      await until(()=>probes===1); assert.equal(logins(),0);
      ready=true;probe.resolve(json({ok:true,recovered:true})); await Promise.all([first,third]);
      late.resolve(rejected()); assert.deepEqual(await delayed,{key:'/late'});
      assert.equal(probes,1); assert.equal(reads,6); assert.equal(logins(),0);
      assert.equal(events.filter(e=>e==='auth-ok').length,1);
    """,
    "failed_silent_probe_prompts_once_without_recursion": r"""
      const probe=deferred(); let probes=0,ready=false;
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return probe.promise;}
        return ready?json({ok:true}):rejected();
      };
      const attempts=Promise.allSettled([api.raw('/a'),api.raw('/b')]);
      await until(()=>probes===1); assert.equal(logins(),0);
      probe.resolve(json({ok:false,needLogin:true}));
      await until(()=>logins()===1);
      const third=api.raw('/c');
      ready=true;window.dispatchEvent(new CustomEvent('auth-ok'));
      const results=await attempts;
      assert.ok(results.every(r=>r.status==='fulfilled'));
      await third;
      assert.equal(probes,1); assert.equal(logins(),1);
    """,
    "repeated_auth_loss_keeps_read_accepted_with_backoff": r"""
      let reads=0, probes=0;
      const timeout=globalThis.setTimeout;
      globalThis.setTimeout=(fn,ms,...args)=>timeout(fn,ms===1000?1:ms,...args);
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return json({ok:true});}
        reads++; return reads<4?rejected():json({ok:true});
      };
      assert.deepEqual(await api.raw('/repeated-expiry'),{ok:true});
      assert.equal(reads,4); assert.equal(probes,3); assert.equal(logins(),0);
    """,
    "probe_auth_rejection_prompts_once_without_recursive_probes": r"""
      const calls=[],ctl=new AbortController();
      globalThis.fetch=async path => {calls.push(path);return rejected();};
      const pending=api.raw('/a',{signal:ctl.signal}).catch(e=>e);
      await until(()=>logins()===1);ctl.abort();assert.equal((await pending).name,'AbortError');
      assert.deepEqual(calls,['/a','/api/auth/probe?recover=1']);
      assert.equal(logins(),1);
    """,
    "permission_network_and_auth_endpoint_do_not_start_probe": r"""
      const calls=[];
      globalThis.fetch=async path => {
        calls.push(path);
        if(path==='/network') throw new TypeError('Failed to fetch');
        return path==='/forbidden' ? json({error:'권한 없음'},403) : rejected();
      };
      await assert.rejects(api.raw('/forbidden'),e=>e.status===403);
      await assert.rejects(api.raw('/network'),e=>e instanceof TypeError);
      await assert.rejects(api.authProbe(),e=>e.status===401);
      await assert.rejects(api.login(),e=>e.status===401);
      assert.deepEqual(calls,['/forbidden','/network','/api/auth/probe','/api/login']);
      assert.equal(logins(),0);
    """,
    "unavailable_or_pending_probe_is_not_interactive_login": r"""
      const ctl=new AbortController();let probes=0;
      globalThis.fetch=async path => path.includes('/auth/probe')
        ? (probes++,json({ok:false,pending:true,needLogin:false})) : rejected();
      const pending=api.raw('/a',{signal:ctl.signal}).catch(e=>e);
      await until(()=>probes===1);ctl.abort();assert.equal((await pending).name,'AbortError');
      assert.equal(logins(),0);
    """,
    "probe_transport_failure_does_not_claim_login_required": r"""
      const ctl=new AbortController();let probes=0;
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++;throw new TypeError('offline');}
        return rejected();
      };
      const pending=api.raw('/a',{signal:ctl.signal}).catch(e=>e);
      await until(()=>probes===1);ctl.abort();assert.equal((await pending).name,'AbortError');
      assert.equal(logins(),0);
    """,
    "recovered_write_is_not_replayed_and_retains_receipt": r"""
      let writes=0, probes=0; const bodies=[];
      globalThis.fetch=async (path,opts) => {
        if(path.includes('/auth/probe')) {probes++; return json({ok:true});}
        writes++; bodies.push(JSON.parse(opts.body));
        return writes===1 ? rejected() : json({ok:true});
      };
      const error=await api.doTransition('DL-1',{id:'31'}).catch(e=>e);
      assert.equal(error.authRecovered,true); assert.equal(error.uncertain,false);
      assert.equal(error.needLogin,false); assert.equal(logins(),0); assert.equal(writes,1);
      assert.match(error.message,/복구/); assert.doesNotMatch(error.message,/로그인 후/);
      assert.equal(taskLoadErrorKind(error),'other');
      assert.equal([...storage.keys()].filter(k=>k.startsWith('pending-mutation')).length,1);
      await api.doTransition('DL-1',{id:'31'}); // explicit receipt-aware retry
      assert.equal(writes,2); assert.equal(probes,1);
      assert.equal(bodies[0].clientMutationId,bodies[1].clientMutationId);
      assert.equal([...storage.keys()].filter(k=>k.startsWith('pending-mutation')).length,0);
    """,
    "uncertain_write_never_replayed_or_downgraded": r"""
      let writes=0, probes=0;
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return json({ok:true});}
        writes++; return rejected({uncertain:true});
      };
      await assert.rejects(api.createTask({summary:'keep draft',clientMutationId:'one'}),
        e=>e.uncertain && e.authRecovered && !e.needLogin);
      assert.equal(writes,1); assert.equal(probes,1);
      globalThis.fetch=async()=>{writes++; throw new TypeError('response lost');};
      await assert.rejects(api.createTask({summary:'keep draft',clientMutationId:'two'}),e=>e.uncertain);
      assert.equal(writes,2); assert.equal(probes,1); assert.equal(logins(),0);
    """,
    "caller_abort_does_not_cancel_other_read_or_replay_aborted_request": r"""
      const probe=deferred(), ctl=new AbortController(); let probes=0;
      const reads=new Map();
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return probe.promise;}
        const n=(reads.get(path)||0)+1; reads.set(path,n);
        return n===1 ? rejected() : json({ok:true});
      };
      const cancelled=api.raw('/cancel',{signal:ctl.signal}).catch(e=>e);
      const active=api.raw('/active'); await until(()=>probes===1);
      ctl.abort(); assert.equal((await cancelled).name,'AbortError');
      probe.resolve(json({ok:true})); await active;
      assert.equal(reads.get('/cancel'),1); assert.equal(reads.get('/active'),2);
      assert.equal(probes,1); assert.equal(logins(),0);
    """,
    "rejected_write_timeout_while_renewing_is_not_uncertain": r"""
      const probe=deferred(); let probes=0, writes=0;
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return probe.promise;}
        writes++; return rejected();
      };
      await assert.rejects(api.raw('/write',{method:'POST',mutation:true,timeoutMs:20}),
        e=>e.authRecoveryPending && !e.uncertain);
      assert.equal(probes,1); assert.equal(writes,1);
      probe.resolve(json({ok:true})); await until(()=>events.includes('auth-ok'));
    """,
    "stream_header_retries_but_partial_stream_does_not_replay": r"""
      let reads=0, probes=0; const received=[];
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return json({ok:true});}
        reads++; return reads===1 ? rejected()
          : new Response('{"type":"snapshot","sequence":1}\n{"type":"done"}\n');
      };
      await api.myTasksStream({},event=>received.push(event));
      assert.deepEqual(received.map(e=>e.type),['snapshot','done']);
      assert.equal(reads,2); assert.equal(probes,1);
      globalThis.fetch=async path => {
        if(path.includes('/auth/probe')) {probes++; return json({ok:true});}
        reads++; return new Response('{"type":"snapshot","sequence":2}\n'
          +'{"type":"error","needLogin":true,"error":"session expired"}\n');
      };
      await assert.rejects(api.myTasksStream({},event=>received.push(event)),e=>e.authRecovered && !e.needLogin);
      assert.equal(reads,3); assert.equal(probes,2); assert.equal(logins(),0);
      assert.deepEqual(received.map(e=>e.type),['snapshot','done','snapshot']);
    """,
}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=SCENARIOS)
def test_api_silent_auth_recovery(scenario):
    node = shutil.which("node")
    bundled = REPO_ROOT.parent / '.venv/Lib/site-packages/playwright/driver/node.exe'
    if not node and bundled.is_file():
        node = str(bundled)
    if not node:
        pytest.skip("Node.js is required for frontend transport tests")
    script = r"""
      import assert from 'node:assert/strict';
      globalThis.window=new EventTarget();
      globalThis.CustomEvent=class extends Event {constructor(name,opts){super(name);this.detail=opts?.detail;}};
      const storage=new Map();
      globalThis.localStorage={getItem:k=>storage.get(k)||null,setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)};
      globalThis.sessionStorage=localStorage;
      const interval=globalThis.setInterval;
      globalThis.setInterval=(...args)=>{const timer=interval(...args);timer.unref();return timer;};
      const events=[];
      for(const kind of ['auth-ok','need-login']) window.addEventListener(kind,()=>events.push(kind));
      const logins=()=>events.filter(e=>e==='need-login').length;
      const json=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}});
      const rejected=(extra={})=>json({needLogin:true,detail:'session expired',...extra},401);
      const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return{promise,resolve};};
      const until=async predicate=>{for(let n=0;n<100;n++){if(predicate())return;await new Promise(r=>setImmediate(r));}throw Error('condition did not settle');};
      const {api}=await import(API);
      const {taskLoadErrorKind}=await import(TASK_MODEL);
      const {workloadErrorKind}=await import(WORKLOAD);
    """
    script += SCENARIOS[scenario]
    for token, relative in [("API", "lib/api.js"), ("TASK_MODEL", "components/mytasks/taskModel.js"),
                            ("WORKLOAD", "components/workload/recovery.js"),
                            ("REFRESH", "components/ui/FloatingRefresh.js"),
                            ("ACTIVITY", "lib/authActivity.js")]:
        script = script.replace(token, json.dumps((STATIC_ROOT / relative).as_uri()))
    result = subprocess.run([node, "--input-type=module"], input=script,
                            capture_output=True, text=True, encoding="utf-8", timeout=12)
    assert result.returncode == 0, result.stderr
