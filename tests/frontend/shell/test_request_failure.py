"""Shared failure meanings and owner-controlled notice actions, without a server."""
import json
import shutil
import subprocess

import pytest

from support.paths import REPO_ROOT, STATIC_ROOT


SCENARIOS = {
    "technical_messages_are_disclosed_only_in_details": r"""
      const {userFacingFailure}=await import(FAILURE);
      for (const error of ['RAW_REMOTE_TRACE', {status:400,message:'RAW_REMOTE_TRACE'},new Error('RAW_REMOTE_TRACE')]) {
        const value=requestFailure(error,{operation:'write'});
        assert.ok(!value.detail.includes('RAW_REMOTE_TRACE'));
        assert.ok(!value.summary.includes('RAW_REMOTE_TRACE'));
        assert.match(value.technical,/RAW_REMOTE_TRACE/);
      }
      const value=requestFailure(userFacingFailure(new Error('RAW_STORAGE_TRACE'), '입력한 내용은 유지됩니다. 저장 공간을 확인해 주세요.'));
      assert.match(value.detail,/저장 공간/);assert.ok(!value.detail.includes('RAW_STORAGE_TRACE'));
      assert.equal(value.summary,'입력한 내용은 유지됩니다.');
      assert.match(value.technical,/RAW_STORAGE_TRACE/);
    """,
    "ai_authentication_requires_configuration_instead_of_jira_login": r"""
      const value=requestFailure({status:401,service:'ai',message:'RAW_AI_CREDENTIALS'});
      assert.equal(value.kind,'auth');assert.equal(value.needsLogin,false);
      assert.match(value.detail,/연결 설정/);assert.ok(!value.detail.includes('RAW_AI_CREDENTIALS'));
    """,
    "partial_reads_preserve_results_and_allow_scoped_retries": r"""
      const value=requestFailure({partial:true,status:503},{operation:'read'});
      assert.equal(value.kind,'partial'); assert.equal(value.canRetry,true);
      assert.match(value.detail,/불러온/);
      assert.equal(requestFailure({partial:true,status:403}).canRetry,false);
      assert.equal(requestFailure({partial:true,status:401}).needsLogin,true);
    """,
    "response_evidence_survives_transport_normalization": r"""
      const {responseFailure,userFacingFailure}=await import(FAILURE);
      const error=responseFailure({error:'child forbidden',service:'confluence',uncertain:true,
        partial:true,created:[{key:'DL-100'}],total:2,executed:true,code:'clone_incomplete'},403);
      assert.equal(error.status,403); assert.equal(error.service,'confluence');
      assert.deepEqual(error.created,[{key:'DL-100'}]); assert.equal(error.total,2);
      assert.equal(error.executed,true); assert.equal(error.uncertain,true);
      assert.equal(error.partial,true); assert.equal(error.code,'clone_incomplete');
      assert.equal(responseFailure({detail:{summary:['Required']}},400).message,'HTTP 400');
      const legacy=requestFailure(userFacingFailure(null,'제목을 입력하세요.',{kind:'validation'}),{operation:'write'});
      assert.match(legacy.detail,/제목을 입력하세요/); assert.equal(legacy.canRetry,false);
    """,
    "permission_never_offers_login_even_with_conflicting_auth_metadata": r"""
      for (const value of [{status:403,needLogin:true}, {status:401,kind:'permission'}]) {
        const result = requestFailure(value);
        assert.equal(result.kind,'permission'); assert.equal(result.needsLogin,false);
        assert.equal(result.canRetry,false);
      }
      assert.equal(requestFailure({message:'login required; HTTP 401'}).needsLogin,false);
      assert.equal(requestFailure({status:404}).kind,'not-found');
      assert.equal(requestFailure({status:404}).canRetry,false);
    """,
    "authentication_is_explicit_and_service_specific": r"""
      const result=requestFailure({status:401,service:'confluence'});
      assert.equal(result.kind,'auth'); assert.equal(result.service,'confluence');
      assert.equal(result.needsLogin,true); assert.match(result.title,/Confluence/);
      assert.equal(requestFailure({needLogin:true}).needsLogin,true);
      assert.equal(requestFailure({status:401,authRecovered:true}).kind,'auth-recovered');
      const pending=requestFailure({status:401,authRecoveryPending:true});
      assert.equal(pending.kind,'auth-pending'); assert.equal(pending.needsLogin,false);
      assert.equal(pending.canRetry,false);
    """,
    "timeouts_and_server_failures_allow_only_read_retries": r"""
      for (const error of [{reason:'request_timeout'},{status:504},{status:503},{status:429},new TypeError('fetch failed')]) {
        assert.equal(requestFailure(error).canRetry,true);
        assert.equal(requestFailure(error,{operation:'write'}).canRetry,false);
      }
      assert.equal(requestFailure({reason:'upstream_timeout'}).kind,'timeout');
      assert.equal(requestFailure({status:503}).kind,'server');
      assert.equal(requestFailure({status:429}).kind,'busy');
      assert.equal(requestFailure(new TypeError('fetch failed')).kind,'network');
      assert.equal(requestFailure({status:503},{service:'app'}).service,'app');
    """,
    "unknown_write_outcome_requires_reconciliation_not_resubmission": r"""
      const value=requestFailure({status:401,needLogin:true,uncertain:true},{operation:'write'});
      assert.equal(value.kind,'uncertain'); assert.equal(value.uncertain,true);
      assert.equal(value.canRetry,false); assert.equal(value.needsLogin,true);
      assert.equal(requestFailure({status:403,needLogin:true,uncertain:true},{operation:'write'}).needsLogin,false);
      const partial=requestFailure({status:503,partial:true},{operation:'write'});
      assert.equal(partial.kind,'partial'); assert.equal(partial.canRetry,false);
      assert.equal(requestFailure({name:'AbortError',uncertain:true},{operation:'write'}).kind,'uncertain');
      assert.equal(requestFailure({name:'AbortError'}),null);
      assert.equal(requestFailure(null),null); assert.equal(requestFailure(''),null);
    """,
    "validation_and_technical_details_accept_objects_without_rendered_object_literals": r"""
      const result=requestFailure({status:400,detail:{summary:['Required'],count:1n}},{context:'티켓 저장'});
      assert.equal(result.kind,'validation'); assert.equal(result.canRetry,false);
      assert.match(result.technical,/Required/); assert.match(result.technical,/count/);
      assert.doesNotMatch(result.technical,/\[object Object\]/);
      assert.equal(requestFailure('plain server detail').technical,'plain server detail');
      const cycle={detail:{message:'nested'}}; cycle.detail.parent=cycle;
      assert.match(requestFailure(cycle).technical,/nested/);
      assert.doesNotThrow(()=>requestFailure(Object.defineProperty({},'message',{get(){throw Error('getter');}})));
      const long=requestFailure({message:'x'.repeat(10000)});
      assert.ok(long.technical.length>=10000);
    """,
    "notice_actions_are_explicit_scoped_and_keep_full_copy_out_of_the_preview": r"""
      const {default:Notice}=await import(NOTICE);
      const make=(error,extra={})=>{
        const vm={...Notice.data(),error,service:'jira',context:'',operation:'read',
          retry:null,check:null,retryLabel:'',cached:false,busy:false,...extra};
        Object.assign(vm,Notice.methods);
        for(const [key,fn] of Object.entries(Notice.computed)) Object.defineProperty(vm,key,{get:()=>fn.call(vm)});
        return vm;
      };
      let calls=0;
      const retry=async()=>{calls++;};
      const read=make({status:503},{retry});
      assert.equal(read.showRetry,true); assert.equal(calls,0);
      await read.runAction(read.retry); assert.equal(calls,1);
      assert.equal(make({status:503},{operation:'write',retry}).showRetry,false);
      const pending=make({uncertain:true},{operation:'write',retry,check:retry});
      assert.equal(pending.showRetry,false); assert.equal(pending.showCheck,true);
      const events=[];globalThis.window={dispatchEvent:event=>events.push(event)};
      globalThis.CustomEvent=class {constructor(type,{detail}){this.type=type;this.detail=detail;}};
      const auth=make({status:401,service:'confluence'});
      auth.requestLogin();
      assert.equal(events[0].type,'request-service-login');
      assert.deepEqual(events[0].detail,{service:'confluence'});
      const huge=make({message:'y'.repeat(10000)});
      const {default:Details}=await import(DETAILS);
      const details={...Details.data(),failure:huge.failure};
      Object.assign(details,Details.methods);
      assert.ok(Details.computed.technicalPreview.call(details).length<5000);
      let copied='';Object.defineProperty(globalThis,'navigator',{configurable:true,
        value:{clipboard:{writeText:async text=>{copied=text;}}}});
      assert.equal(copied,''); await details.copyDetails();
      assert.equal(copied,huge.failure.technical); assert.ok(copied.length>=10000);
    """,
}


@pytest.mark.parametrize("scenario", SCENARIOS, ids=SCENARIOS)
def test_request_failure(scenario):
    node = shutil.which("node")
    bundled = REPO_ROOT.parent / ".venv/Lib/site-packages/playwright/driver/node.exe"
    if not node and bundled.is_file():
        node = str(bundled)
    if not node:
        pytest.skip("Node.js is required for frontend behavior tests")
    source = "import assert from 'node:assert/strict';\n"
    source += "const {requestFailure}=await import(" + json.dumps((STATIC_ROOT / "lib/requestFailure.js").as_uri()) + ");\n"
    source += SCENARIOS[scenario].replace("NOTICE", json.dumps((STATIC_ROOT / "components/ui/RequestNotice.js").as_uri())).replace("FAILURE", json.dumps((STATIC_ROOT / "lib/requestFailure.js").as_uri())).replace("DETAILS", json.dumps((STATIC_ROOT / "components/ui/RequestFailureDetails.js").as_uri()))
    result = subprocess.run([node, "--input-type=module"], input=source,
                            capture_output=True, text=True, encoding="utf-8", timeout=12)
    assert result.returncode == 0, result.stderr
