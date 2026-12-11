import { CacheMemo } from "./cacheMemo.js";
import { RequestPool } from "./requestPool.js";
import { PriorityControls } from "./priorityControls.js";
import { rememberDraftContext } from "./draftIdentity.js";
import { createAuthRecovery } from "./apiAuth.js";
import { responseFailure } from "./requestFailure.js";
// api.js — 백엔드 리소스 호출 래퍼. 401 needLogin 을 전역 이벤트로 알린다(LoginOverlay 가 수신).
// GET 응답을 URL 키로 memo(프로미스 캐시) → 탭 전환/중복요청 재fetch 방지. refresh() 에서 clear.
// updated: 2026-07-09
import { clearPendingMutation, loadPendingMutation, newMutationId,
         savePendingMutation } from "./mutationId.js";
// The deadline covers network/retries/body parsing; queue and auth waits are separate.
// Slow Jira waits asynchronously; the request pools keep admitted work bounded.
const REQUEST_TIMEOUT_MS = 240 * 1000;
const TIMELINE_TIMEOUT_MS = 240 * 1000;
const readPool = new RequestPool(6);
const writePool = new RequestPool(2);
const controlPool = new RequestPool(2);
// Six HTTP/1 connections: four payloads, one auth/refresh and one fast
// management request. Metadata and edit reads also consume the payload budget.
const fastManagement = new PriorityControls();
// Quit/restart can take the auth/refresh connection even when a login response
// holds the other management connection. Only safe probes/refreshes are preempted.
const recoveryControls = new PriorityControls();
const payloadNetworkPool = new RequestPool(4);
const businessNetworkPool = new RequestPool(2);
const writeNetworkPool = new RequestPool(1);
const editReadPool = new RequestPool(1);
const refreshReadPool = new RequestPool(2);
const fastManagementPath = path => /^\/api\/(?:login|status|update|health\/live|app\/(?:open|quit|update-restart|rev))\/?(?:\?|$)/.test(path);
const slowManagementPath = path => /^\/api\/(?:auth\/|refresh\/?(?:\?|$))/.test(path);
const lifecyclePath = path => /^\/api\/app\/(?:quit|update-restart)\/?(?:\?|$)/.test(path);
const editReadPath = path => /^\/api\/ticket\/[^/?]+\/(?:editmeta|menu)(?:\?|$)/.test(path)
  || /^\/api\/ticket\/[^/?]+\?fresh=1(?:&|$)/.test(path);

const authRecovery = createAuthRecovery({
  probe: signal => req("/api/auth/probe?recover=1", { method: "POST", signal, timeoutMs: REQUEST_TIMEOUT_MS }),
  loginRequired: () => { watchAuth(); window.dispatchEvent(new CustomEvent("need-login", { detail: { silentFailed: true } })); },
  recovered: () => window.dispatchEvent(new CustomEvent("auth-ok")),
});
const authControlPath = path => /^\/api\/(?:auth\/|login(?:[/?]|$)|status(?:[/?]|$))/.test(path);
class ResumeAfterAuth extends Error {
  constructor(generation) { super('Authentication recovery pending'); this.generation = generation; }
}
const trackingControlPath = (path, method) => {
  const [pathname, query = ''] = String(path).split('?',2);
  if (method === 'GET') return /^\/api\/tracking\/runs\/[^/]+\/status\/?$/.test(pathname)
    || (pathname.replace(/\/$/,'') === '/api/tracking/runs' && new URLSearchParams(query).get('view') === 'status');
  return method === 'POST' && /^\/api\/tracking\/runs\/[^/]+\/cancel\/?$/.test(pathname)
    && new URLSearchParams(query).get('view') === 'status';
};

function authError(body, recovery) {
  const error = responseFailure(body, 401);
  error.message = recovery?.ok
    ? "인증 연결을 복구했습니다. 입력은 보존되었습니다. 같은 내용으로 다시 시도하세요."
    : recovery && !recovery.needLogin
      ? "백그라운드 연결 확인이 아직 끝나지 않았습니다. 입력은 보존되며 잠시 후 다시 시도할 수 있습니다."
      : error.message;
  error.status = 401;
  error.needLogin = !!(body?.needLogin && (!recovery || recovery.needLogin));
  error.uncertain = !!body?.uncertain;
  error.authRecovered = !!recovery?.ok;
  error.authRecoveryPending = !!(recovery && !recovery.ok && !recovery.needLogin);
  return error;
}

async function fetchWithAuth(path, options, waitForRecovery = fn => fn()) {
  const safe = /^(GET|HEAD)$/.test(String(options.method || "GET").toUpperCase())
    || (path === '/api/refresh' && options.method === 'POST');
  for (let attempt = 0; ; attempt++) {
    const generation = authRecovery.generation;
    const response = await withinRequest(fetch(path, options), options.signal);
    if (response.status !== 401) return response;
    let b = {};
    try { b = await withinRequest(response.clone().json(), options.signal); }
    catch (error) { if (options.signal?.aborted) throw error; }
    if (b.service === "confluence") {
      const error = responseFailure(b, 401, "Confluence 인증을 확인해 주세요.");
      error.reason = b.reason || 'authentication';
      throw error;
    }
    let recovery = null;
    if (b.needLogin && !authControlPath(path)) {
      if (safe) {
        // Refresh owns the preemptible control connection. Release its outer lease
        // before waiting for the probe that must use that same connection.
        if (path === '/api/refresh') throw new ResumeAfterAuth(generation);
        await waitForRecovery(async () => {
          if (attempt) {
            let timer;
            try { await withinRequest(new Promise(resolve => { timer = setTimeout(resolve, 1000); }), options.signal); }
            finally { clearTimeout(timer); }
          }
          return authRecovery.wait(generation, options.signal);
        });
        continue;
      }
      // A compound write may have changed Jira before failing. Keep its original
      // mutation receipt; only an explicit receipt-aware retry can resubmit it.
      try { recovery = await authRecovery.recover(generation, options.signal); }
      catch (error) { error.authRejected = true; error.uncertain = !!b.uncertain; throw error; }
    }
    throw authError(b, recovery);
  }
}

// Body readers and retry waits must share fetch's cancellation/deadline, even if a transport
// has already delivered its headers or does not promptly reject on abort.
function withinRequest(pending, signal) {
  return new Promise((resolve, reject) => {
    const abort = () => finish(reject, signal.reason || new DOMException('Aborted', 'AbortError'));
    const finish = (settle, value) => { signal.removeEventListener('abort', abort); settle(value); };
    signal.addEventListener('abort', abort, { once: true });
    Promise.resolve(pending).then(value => finish(resolve, value), error => finish(reject, error));
    if (signal.aborted) abort();
  });
}

async function req(path, opts) {
  for (;;) {
    try {
      if (slowManagementPath(path) || lifecyclePath(path)) return await recoveryControls.run(
        signal => request(path, { ...opts, signal }), opts?.signal, !lifecyclePath(path));
      if (fastManagementPath(path)) return await fastManagement.run(
        signal => request(path, { ...opts, signal }), opts?.signal,
        /^\/api\/status\/?(?:\?|$)/.test(path) && /^(GET|HEAD)$/.test(String(opts?.method || 'GET').toUpperCase()));
      return await request(path, opts);
    } catch (error) {
      if (!(error instanceof ResumeAfterAuth)) throw error;
      await authRecovery.wait(error.generation, opts?.signal);
    }
  }
}

async function request(path, opts) {
  // 브라우저 fetch 기본값은 무한 대기다. 서버/SSO worker 가 비정상 상태여도 화면의 버튼과
  // 새로고침은 다시 눌릴 수 있어야 하므로 모든 요청에 상한을 둔다. 로그인·업로드처럼 사람이
  // 오래 기다리는 동작만 호출부에서 timeoutMs 를 넓힌다.
  const o = Object.assign({}, opts || {});
  const onCacheMetadata = o.onCacheMetadata; delete o.onCacheMetadata;
  const mutation = !!o.mutation;
  delete o.mutation;                 // fetch 옵션이 아니라 실패 의미를 보존하기 위한 LTM 힌트
  const timeoutMs = Number(o.timeoutMs) || REQUEST_TIMEOUT_MS;
  delete o.timeoutMs;
  const callerSignal = o.signal;
  const ctl = new AbortController();
  let timedOut = false;
  const abortFromCaller = () => ctl.abort(callerSignal && callerSignal.reason);
  if (callerSignal) {
    if (callerSignal.aborted) abortFromCaller();
    else callerSignal.addEventListener("abort", abortFromCaller, { once: true });
  }
  o.signal = ctl.signal;
  const read = !mutation && /^(GET|HEAD)$/.test(String(o.method || 'GET').toUpperCase());
  let timer, r, release, releaseNetwork, releasePayload, started = false;
  let remaining = timeoutMs, armedAt = 0;
  const arm = () => {
    armedAt = Date.now();
    timer = setTimeout(() => { timedOut = true; ctl.abort(); }, Math.max(1, remaining));
  };
  const fast = fastManagementPath(path), slow = slowManagementPath(path);
  const control = authControlPath(path) || /^\/api\/(?:health|app\/diagnostics)(?:[/?]|$)/.test(path)
    || trackingControlPath(path, String(o.method || 'GET').toUpperCase());
  const editRead = read && editReadPath(path);
  const priorityRead = read && !!refreshPending;
  const releaseConnection = () => {
    releasePayload?.(); releasePayload = null;
    releaseNetwork?.(); releaseNetwork = null;
  };
  const acquireConnection = async () => {
    if (fast || slow) return; // The outer PriorityControls lease covers headers and body.
    if (!control && !editRead && !priorityRead)
      releaseNetwork = await (read ? businessNetworkPool : writeNetworkPool).acquire(ctl.signal);
    releasePayload = await payloadNetworkPool.acquire(ctl.signal, priorityRead ? -1 : 0);
  };
  const waitForRecovery = async fn => {
    clearTimeout(timer); remaining -= Date.now() - armedAt;
    releaseConnection();
    const result = await fn();
    await acquireConnection();
    arm();
    return result;
  };
  try {
    if (!fast && !slow) release = await (priorityRead ? refreshReadPool : control ? controlPool
      : editRead ? editReadPool : read ? readPool : writePool).acquire(ctl.signal);
    await acquireConnection();
    // Queue and auth waits do not spend the actual network response budget.
    arm();
    for (let attempt = 0; ; attempt++) {
      ctl.signal.throwIfAborted();
      // Auth recovery owns its abort classification (in particular a rejected write).
      started = true;
      r = await fetchWithAuth(path, o, waitForRecovery);
      ctl.signal.throwIfAborted();
      if (r.ok) break;
      let body = {};
      try { body = await withinRequest(r.clone().json(), ctl.signal); }
      catch (error) { if (ctl.signal.aborted) throw error; } // non-JSON rejection
      const changedRead = attempt === 0 && r.status === 503 && body?.code === 'query_state_changed'
        && body.retryable === true && body.needLogin === false && !body.uncertain;
      const refusedRead = attempt < 2 && (r.status === 429 || r.status === 503)
        && body.retryable === true && body.executed === false && body.needLogin !== true && !body.uncertain;
      if (read && (changedRead || refusedRead)) {
        // A cold dialog can fan out beyond server admission. Retry only safe reads
        // with explicit refusal proof, within this request's original abort/deadline.
        const after = r.headers?.get?.('Retry-After');
        const seconds = after != null && /^\d+$/.test(after.trim()) ? Number(after) : NaN;
        const date = after != null ? Date.parse(after) : NaN;
        const delay = Number.isFinite(seconds) ? seconds * 1000
          : Number.isFinite(date) ? Math.max(0, date - Date.now()) : 1000;
        let retryTimer;
        try {
          await withinRequest(new Promise(resolve => {
            // The original timer owns expiry. Rounding a remaining-time sleep can wake
            // slightly before that timer and accidentally start another request at the limit.
            retryTimer = setTimeout(resolve, Math.min(delay, timeoutMs));
          }), ctl.signal);
        } finally { clearTimeout(retryTimer); }
        continue;
      }
      throw responseFailure(body, r.status);
    }
    const revisionHeader = r.headers?.get?.('X-LTM-Policy-Revision');
    if (path !== '/api/prefs' && revisionHeader != null && Number(revisionHeader) !== policyRevision && !policyRefresh) {
      policyRefresh = req('/api/prefs').then(p => applyPrefs(p)).catch(() => {}).finally(() => { policyRefresh = null; });
    }
    if (onCacheMetadata && r.headers?.get) {
      const number = (key) => { const v = r.headers.get('X-LTM-' + key); return v ? Number(v) : undefined; };
      onCacheMetadata({ fetchedAt: number('Comments-Fetched-At') ?? number('Fetched-At'), freshUntil: number('Fresh-Until'),
                        displayUntil: number('Display-Until'),
                        commentsComplete: number('Comments-Complete'), commentsTotal: number('Comments-Total'),
                        displayKind: r.headers.get('X-LTM-Display-Kind') || undefined });
    }
    return await withinRequest(r.json(), ctl.signal);
  } catch (e) {
    if (timedOut) {
      const read = /^(GET|HEAD)$/.test(String(o.method || 'GET').toUpperCase());
      const error = new Error(read ? '응답 대기 시간이 초과되었습니다. 잠시 후 다시 시도할 수 있습니다.'
        : "요청 시간이 초과되었습니다. 입력은 보존되며 잠시 후 다시 시도할 수 있습니다.");
      error.reason = 'request_timeout'; error.retryable = read;
      error.uncertain = !!e.uncertain || (mutation && started && !e.authRejected);
      if (!started) error.executed = false;
      error.authRecoveryPending = !!e.authRejected;
      throw error;
    }
    if (mutation && e && !e.status && !e.authRejected) e.uncertain = started;
    throw e;
  } finally {
    releaseConnection();
    release?.();
    clearTimeout(timer);
    if (callerSignal) callerSignal.removeEventListener("abort", abortFromCaller);
  }
}

/** Read newline-delimited JSON incrementally.  The timeout is inactivity-based: every completed
 *  leaf resets it, while a filter change aborts immediately through the caller's signal. */
async function streamNdjson(path, onEvent, signal) {
  const ctl = new AbortController();
  let timedOut = false, timer = null, releaseNetwork, releasePayload, releasePriority;
  const priority = !!refreshPending;
  const abortFromCaller = () => ctl.abort();
  if (signal) {
    if (signal.aborted) ctl.abort();
    else signal.addEventListener("abort", abortFromCaller, { once: true });
  }
  const arm = () => {
    clearTimeout(timer);
    timer = setTimeout(() => { timedOut = true; ctl.abort(); }, REQUEST_TIMEOUT_MS);
  };
  const acquireConnection = async () => {
    if (!priority) releaseNetwork = await businessNetworkPool.acquire(ctl.signal);
    releasePayload = await payloadNetworkPool.acquire(ctl.signal, priority ? -1 : 0);
  };
  try {
    if (priority) releasePriority = await refreshReadPool.acquire(ctl.signal);
    await acquireConnection();
    ctl.signal.throwIfAborted();
    arm();
    const generation = authRecovery.generation;
    const response = await fetchWithAuth(path, {
      signal: ctl.signal, headers: { Accept: "application/x-ndjson" }, cache: "no-store",
    }, async fn => {
      clearTimeout(timer); releasePayload?.(); releasePayload = null;
      releaseNetwork?.(); releaseNetwork = null;
      await fn();
      await acquireConnection();
      arm();
    });
    if (!response.ok) {
      let body = {};
      try { body = await withinRequest(response.json(), ctl.signal); } catch (_) { /* Preserve the HTTP status. */ }
      throw responseFailure(body, response.status);
    }
    const decoder = new TextDecoder();
    let pending = "";
    const consume = (text) => {
      pending += text;
      const lines = pending.split("\n");
      pending = lines.pop() || "";
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.type === "error") {
          throw event.needLogin ? authError(event, null)
            : responseFailure(event, event.status || 503, "Task 스트림을 불러오지 못했습니다.");
        }
        onEvent(event);
      }
    };
    let reader;
    try {
      if (!response.body || !response.body.getReader) {
        consume(await response.text() + "\n");
        return;
      }
      reader = response.body.getReader();
      while (true) {
        const part = await reader.read();
        if (part.done) break;
        arm();
        consume(decoder.decode(part.value, { stream: true }));
      }
      consume(decoder.decode() + (pending ? "\n" : ""));
    } catch (error) {
      if (error.needLogin) {
        // Some snapshots have already been published: repair authentication, but let the
        // existing per-axis retry merge the rest instead of replaying a partially read stream.
        const recovery = await authRecovery.recover(generation, ctl.signal);
        throw authError({ needLogin: true, detail: error.message }, recovery);
      }
      throw error;
    } finally {
      if (reader) await reader.cancel().catch(() => {});
    }
  } catch (error) {
    if (timedOut) throw Object.assign(new Error("요청 시간이 초과되었습니다. 앱은 계속 실행 중이며 잠시 후 다시 시도할 수 있습니다."),
      {reason: 'request_timeout', retryable: true});
    throw error;
  } finally {
    releasePriority?.();
    releasePayload?.();
    releaseNetwork?.();
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", abortFromCaller);
  }
}

// memo 는 **LRU 상한**을 둔다 — 앱 창은 트레이 상주로 며칠씩 살아 있는데, 무한 memo 면
// 열람한 모든 티켓의 본문·코멘트·타임라인 JSON 이 힙에 계속 쌓인다(장기 사용 메모리 증가의 주범).
// 최근 300개면 "다시 열면 즉시" 체감은 유지되면서 힙은 일정 수준에서 멈춘다.
const _memo = new CacheMemo(req, detail => window.dispatchEvent(new CustomEvent('api-cache-updated', { detail })));
function get(path, opts) { return _memo.get(path, opts); }
function resetPersonActor() { _memo.delete("/api/me"); }
function loadMe() { return get("/api/me"); }
window.addEventListener("need-login", resetPersonActor);
let policyRevision = -1, policyRefresh = null;
function applyPrefs(p, broadcast = false) {
  if (!p?.cachePolicy || p.policyRevision === policyRevision) return p;
  policyRevision = p.policyRevision;
  _memo.configure(p.cachePolicy);
  window.dispatchEvent(new CustomEvent('cache-policy-changed', { detail: p }));
  if (broadcast) { try { localStorage.setItem('ltm-cache-policy', JSON.stringify(p)); } catch (_) {} }
  return p;
}
window.addEventListener('storage', e => {
  if (e.key === 'ltm-cache-policy' && e.newValue) { try { applyPrefs(JSON.parse(e.newValue)); } catch (_) {} }
});
// 쓰기 후 그 티켓 관련 GET memo 를 비워 다음 조회가 최신을 읽게 한다(코멘트·첨부·타임라인 등).
function evict(sub) { for (const k of Array.from(_memo.keys())) if (k.includes(sub)) _memo.invalidate(k); }
function forgetTicket(key) {
  const encoded = encodeURIComponent(key);
  for (const path of Array.from(_memo.keys())) {
    if (!path.split('?')[0].split('/').includes(encoded)) continue;
    _memo.delete(path);
    window.dispatchEvent(new CustomEvent('api-cache-updated', { detail: { path, value: null, removed: true } }));
  }
}
// 하위/형제/조상 **목록**은 **다른 티켓의** 것도 이 티켓 변화에 낡는다(부모 키를 프론트가 모름).
// 상태·담당·제목 변경, 하위 생성/삭제 후엔 이 목록 memo 를 통째로 비워, **부모 다이얼로그의 자식
// 목록**(리포트된 버그: 하위 상태 바꿨는데 부모의 자식목록엔 반영 안 됨)이 최신을 받게 한다.
function evictLists() { evict("/children"); evict("/siblings"); evict("/ancestors"); }

// ── 인증 복귀 감시 ────────────────────────────────────────────────────────────
// **리포트된 버그**: prod 첫 기동에서 각 탭이 '불러오는 중' 에서 안 끝난다. 원인은 두 겹이었다.
//
//  1) 런처(run.py)가 최초 1회 SSO 를 **서버 자기 창으로** 돌린다. 그 경로에서는 프론트가
//     /api/login 을 부른 적이 없어 auth-ok 를 **영영 못 받는다**. 인증이 끝나도 화면은 그걸
//     모르니 아무도 다시 받지 않는다. (상단 배너만 혼자 'ok' 로 바뀌고 입을 다물었다.)
//  2) 설령 auth-ok 가 와도 아래 memo 가 **세션 없이 떠난 그 요청의 프로미스를 그대로** 돌려줘,
//     재시도가 죽은 요청에 다시 매달렸다. Ctrl+Shift+R 만 들었던 이유가 이것이다(새 페이지 =
//     빈 memo). 그래서 사용자에겐 '강제 새로고침 전엔 안 뜬다' 로 보였다.
//
// → 미인증을 알게 되면 /api/status(**Jira 를 타지 않는** 경량 상태)를 지켜보다가, 인증이 서면
//   memo 를 비우고 auth-ok 를 쏜다. 각 화면은 이미 auth-ok 에서 다시 받도록 돼 있다.
const AUTH_POLL_MS = 2500, AUTH_WATCH_MAX = 15 * 60 * 1000;
let _authTimer = null, _authUntil = 0, _authGeneration = 0;

function stopAuthWatch() { if (_authTimer) { clearInterval(_authTimer); _authTimer = null; } }

/** 미인증을 알게 됐을 때 부른다. 인증이 서는 순간을 잡아 화면들을 깨운다(중복 호출 안전). */
export function watchAuth() {
  _authUntil = Date.now() + AUTH_WATCH_MAX;      // 되살아날 기미가 없으면 영원히 돌지는 않는다
  if (_authTimer) return;
  _authTimer = setInterval(() => {
    if (Date.now() > _authUntil) return stopAuthWatch();
    const generation = _authGeneration;
    req("/api/status").then((s) => {
      if (generation !== _authGeneration) return; // an old poll cannot finish a newer login
      if (s?.loginAttempt) window.dispatchEvent(new CustomEvent("auth-login-state", { detail: s.loginAttempt }));
      if (!s || s.needLogin || s.down || (s.mode && s.mode !== "ok")) return;
      _memo.clear();                             // ★ 죽은 요청을 버린다 — 안 비우면 재시도가 거기 매달린다
      stopAuthWatch();
      window.dispatchEvent(new CustomEvent("auth-ok"));
    }).catch(() => { /* 서버가 잠깐 안 닿는 것 — 다음 주기에 다시 본다 */ });
  }, AUTH_POLL_MS);
}

// LoginOverlay 가 직접 로그인해 성공한 경로도 같은 청소가 필요하다. 이 리스너는 **모듈 평가
// 시점**에 걸리므로 어떤 컴포넌트의 auth-ok 처리보다 **먼저** 돈다 — 화면들이 다시 받을 때는
// memo 가 이미 비어 있어 진짜 새 요청이 나간다(등록 순서가 곧 실행 순서다).
window.addEventListener("auth-ok", () => {
  authRecovery.authenticated();
  _memo.clear(); stopAuthWatch(); resetPersonActor();
});

function jsonReq(path, method, body, opts) {
  return req(path, { method, headers: { "Content-Type": "application/json" },
                     body: JSON.stringify(body || {}), ...(opts || {}) });
}

/** No-screen transitions (Task drag/cascade) do not have a dialog instance to own retry state.
 * Keep their exact request in the same durable ledger contract as TransitionDialog so repeating
 * the action after auth/network recovery reconciles the old write instead of issuing a new one. */
function transitionReq(key, body) {
  const requested = Object.assign({}, body || {});
  const managed = !requested.clientMutationId;
  const scope = "transition-api:" + String(key || "").toUpperCase()
    + ":" + String(requested.id || "");
  let payload = requested;
  if (managed) {
    const saved = loadPendingMutation(scope);
    payload = saved && saved.payload ? saved.payload : Object.assign({}, requested, {
      clientMutationId: newMutationId("transition"),
    });
    if (!saved) savePendingMutation(scope, payload.clientMutationId, payload, {
      ticket: key, transitionId: String(payload.id || ""),
    });
  }
  return jsonReq("/api/ticket/" + encodeURIComponent(key) + "/transition",
                 "POST", payload, { mutation: true })
    .then((result) => {
      if (managed) clearPendingMutation(scope);
      evict(key); evictLists(); return result;
    }).catch((error) => {
      if (managed && !(error && (error.uncertain || error.needLogin || error.authRecovered || error.authRecoveryPending))) {
        clearPendingMutation(scope);
      }
      throw error;
    });
}

// 유휴 시간에 **미리 데워 둔다** — get() 은 memo 라, 이때 받아 두면 나중에 팝업/다이얼로그가
// 열릴 때 네트워크 없이 즉시 뜬다(실패는 조용히 무시 — 어차피 필요할 때 다시 받는다).
function idle(fn) { (window.requestIdleCallback || ((f) => setTimeout(f, 250)))(fn); }

async function searchWithAuth(q, scope, only, options) {
  const path = '/api/search?q=' + encodeURIComponent(q) + '&scope=' + encodeURIComponent(scope || 'scoped');
  let generation = authRecovery.generation;
  let result = await req(path + (only ? '&only=' + encodeURIComponent(only) : ''), options);
  for (let attempt = 0; result?.jira?.needLogin === true; attempt++) {
    if (attempt) {
      let timer;
      try {
        const delay = new Promise(resolve => { timer = setTimeout(resolve, 1000); });
        await (options?.signal ? withinRequest(delay, options.signal) : delay);
      } finally { clearTimeout(timer); }
    }
    // Search reports source failures inside HTTP200. Keep healthy sources and join
    // the ordinary read coordinator instead of leaving the expired Jira result stuck.
    await authRecovery.wait(generation, options?.signal);
    generation = authRecovery.generation;
    const retry = await req(path + '&only=jira', options);
    result = { ...result, jira: retry.jira };
  }
  return result;
}
function warmGet(u) { try { get(u).catch(() => {}); } catch (e) { /* noop */ } }

let ticketRevision = null, refreshPending = null;
function ticketRevisionUpdated(revision) {
  if (typeof revision !== 'string' || !revision) return;
  const previous = ticketRevision;
  ticketRevision = revision;
  if (previous === null || previous === revision) return;
  _memo.invalidateAll();
  window.dispatchEvent(new CustomEvent('tickets-updated', { detail: { revision } }));
}
function refreshAll() {
  if (refreshPending) return refreshPending;
  refreshPending = req('/api/refresh', { method: 'POST' }).then(async result => {
    _memo.invalidateAll();
    const pending = [];
    window.dispatchEvent(new CustomEvent('data-refresh', {
      detail: { waitUntil: promise => pending.push(Promise.resolve(promise)) },
    }));
    await Promise.all(pending);
    return result;
  }).finally(() => { refreshPending = null; });
  return refreshPending;
}
window.addEventListener('force-refresh', () => {
  refreshAll().then(() => window.dispatchEvent(new CustomEvent('force-refresh-done')),
    error => window.dispatchEvent(new CustomEvent('force-refresh-done', { detail: { error } })));
});
// Local edits reach the current tab immediately; the status revision additionally
// covers writes from MCP, HTTP and other tabs. Neither path discards display data.
window.addEventListener('ticket-changed', () => _memo.invalidateAll());

export const commentBodyPath = (key, comment) => '/api/issue/' + encodeURIComponent(key)
  + '/comments/' + encodeURIComponent(comment.id)
  + '?version=' + encodeURIComponent(comment.updated || comment.date || '');

export const api = {
  health: () => req("/api/health").then(health => { rememberDraftContext(health); return health; }),                                    // 로그인 상태 — memo 제외
  raw: (path, opts) => req(path, opts),                                // memo 없이 매번 조회(설정 메뉴 등)
  readCached: (path, opts) => get(path, opts),
  replaceCached: (path, value) => _memo.replace(path, value),
  evict: (key) => evict(encodeURIComponent(key)),                      // 이 티켓 관련 memo 비우기(강제 새로고침)
  workspaceConfigUpdated: (revision, kind = 'all') => {
    ['/api/wbs', '/api/vit', '/api/workload'].forEach(evict);
    if (kind === 'people' || kind === 'all') ['/api/me', '/api/mention/users'].forEach(evict);
    window.dispatchEvent(new CustomEvent('workspace-config-updated', { detail: { revision, kind } }));
  },
  ticketRefresh: (key) =>                                              // 서버측 파생 캐시까지 비우기
    jsonReq("/api/ticket/" + encodeURIComponent(key) + "/refresh", "POST", {})
      .then((r) => { evict(encodeURIComponent(key)); return r; }).catch(() => {}),
  // ── 유휴 시 미리 데우기(핫캐시) — 로그인 후에만 호출한다(prod 는 세션 준비 전 조회 시 로그인 유발) ──
  warmGlobals: () => idle(() => {                                       // 전역 FieldEdit 기본목록
    warmGet("/api/options/labels"); warmGet("/api/options/components"); warmGet("/api/mention/users?q=");
  }),
  warmTicket: (key) => idle(() => {                                     // 이 티켓의 담당/보고 기본 + 상태 전이 메뉴
    const k = encodeURIComponent(key);
    warmGet("/api/mention/users?q=&key=" + k);
    warmGet("/api/ticket/" + k + "/menu");
  }),
  authProbe: () => req("/api/auth/probe", { method: "POST", timeoutMs: 45 * 1000 }),
  recoverAuth: (signal) => authRecovery.recover(authRecovery.generation, signal),
  waitForAuth: (signal) => authRecovery.wait(authRecovery.generation, signal),
  login: (service = 'jira') => {
    const generation = service === 'jira' ? ++_authGeneration : null;
    const path = '/api/login' + (service === 'jira' ? '' : '?service=' + encodeURIComponent(service));
    return req(path, { method: "POST", timeoutMs: 30 * 1000 }).then(result => {
      if (service === 'jira' && generation === _authGeneration) watchAuth(); // explicit login may be the first auth event
      return result;
    });
  },
  updateInfo: () => req("/api/update"),                                // 업데이트 가능 여부(배포 repo) — memo 제외
  updateRestart: () => req("/api/app/update-restart", { method: "POST" }),   // git pull + 재시작(트레이 경로)
  prefs: () => req("/api/prefs").then(p => applyPrefs(p)),
  setPrefs: (body) => jsonReq("/api/prefs", "PUT", body).then(p => applyPrefs(p, true)),
  cached: (path) => _memo.peek(path),
  cacheMetadata: (path) => _memo.metadata(path),
  cacheRevision: (path) => _memo.revision(path),
  refresh: refreshAll,
  ticketRevisionUpdated,
  wbs: () => get("/api/wbs"),
  epicTree: (key) => get("/api/epic/" + encodeURIComponent(key) + "/tree"),
  vit: () => get("/api/vit"),
  vitShell: () => get("/api/vit/shell"),
  vitModule: (m) => get("/api/vit/module/" + encodeURIComponent(m)),
  vitDetail: (key) => get("/api/vit/" + encodeURIComponent(key)),
  workload: () => get("/api/workload"),
  workloadShell: () => get("/api/workload/shell"),
  workloadModule: (m) => get("/api/workload/module/" + encodeURIComponent(m)),
  // days = 최근 완료(7·14·28), assignedWindow = 할당 Open+In-Progress 갱신기간.
  // 둘 다 URL 에 넣어야 frontend memo 역시 서로 다른 필터 결과를 섞지 않는다.
  workloadPerson: (u, days, assignedWindow) => {
    const path = "/api/workload/person/" + encodeURIComponent(u)
      + "?days=" + (days || 7) + "&assignedWindow=" + encodeURIComponent(assignedWindow || "all");
    return get(path).then((result) => {
      // 부분 실패는 호환상 HTTP 200 + error:true다. 성공 Promise를 memo에 남기면 화면의
      // 사람별 재시도가 같은 실패 객체만 되받고 Jira에는 두 번째 요청조차 가지 않는다.
      if (result && (result.error || (result.partial && result.retryable))) _memo.invalidate(path);
      return result;
    });
  },
  workloadBucket: (u, b, days, assignedWindow) => {
    const path = "/api/workload/" + encodeURIComponent(u) + "/" + b
      + "?days=" + (days || 7) + "&assignedWindow=" + encodeURIComponent(assignedWindow || "all");
    return get(path).then((rows) => {
      if (Array.isArray(rows) && rows.some((row) => row && row.epicResolution
          && row.epicResolution.retryable)) _memo.invalidate(path);
      return rows;
    });
  },
  workloadDetail: (user, days, assignedWindow) => get("/api/workload/" + encodeURIComponent(user)
    + "?days=" + (days || 7) + "&assignedWindow=" + encodeURIComponent(assignedWindow || "all")),
  activity: (user) => {
    const path = "/api/activity/" + encodeURIComponent(user);
    return get(path).then((result) => {
      // The backend intentionally leaves a failed Jira/Confluence source uncached. Mirror that
      // here so reopening the row can retry it instead of replaying a partial Promise forever.
      if (result && result.partial) _memo.invalidate(path);
      return result;
    });
  },
  myTasks: (opts) => {                                                // 내 Task(옵션은 서버 질의 조건)
    const o = opts || {};
    return req("/api/mytasks?scope=" + encodeURIComponent(o.scope || "assignee")
      + "&openFilter=" + encodeURIComponent(o.openFilter || "all")
      + "&progFilter=" + encodeURIComponent(o.progFilter || "all")
      + "&doneFilter=" + encodeURIComponent(o.doneFilter || "1w")
      + "&deferred=1");
  },
  myTasksStream: (opts, onEvent, signal) => {
    const o = opts || {};
    return streamNdjson("/api/mytasks/stream?scope=" + encodeURIComponent(o.scope || "assignee")
      + "&openFilter=" + encodeURIComponent(o.openFilter || "all")
      + "&progFilter=" + encodeURIComponent(o.progFilter || "all")
      + "&doneFilter=" + encodeURIComponent(o.doneFilter || "1w")
      + "&requestToken=" + encodeURIComponent(o.requestToken || ""), onEvent, signal);
  },
  myTasksGroup: (syncId, key) => req("/api/mytasks/sync/" + encodeURIComponent(syncId)
    + "/group/" + encodeURIComponent(key)),
  myTasksEpics: (syncId) => req("/api/mytasks/sync/" + encodeURIComponent(syncId) + "/epics"),
  // Epic 메타의 장기 캐시는 서버가 소유한다. 부분 성공(HTTP 200)을 브라우저 promise memo에
  // 영구 고정하면 누락 key를 다시 시도할 수 없으므로 이 보강 요청은 매번 서버 캐시를 확인한다.
  myTasksEpicMeta: (keys, revalidate = false) => {
    const normalized = Array.from(new Set((keys || [])
      .map((key) => String(key || "").trim().toUpperCase()).filter(Boolean))).sort();
    return req("/api/mytasks/epics?keys=" + encodeURIComponent(normalized.join(","))
      + (revalidate ? "&revalidate=1" : ""));
  },
  search: searchWithAuth,                                             // only=jira|confluence
  confluenceConfig: () => req("/api/confluence/config"),
  confluenceSource: id => req("/api/confluence/pages/" + encodeURIComponent(id) + "/source"),
  confluenceAttachments: (id,start=0) => req("/api/confluence/pages/" + encodeURIComponent(id) + "/attachments?start=" + start),
  confluenceUpdate: (id,payload) => req("/api/confluence/pages/" + encodeURIComponent(id), { method: "PUT", mutation: true,
    headers: { "Content-Type": "application/json", "X-LTM-Confluence": "1" }, body: JSON.stringify(payload) }),
  confluenceCreate: payload => req("/api/confluence/pages", { method: "POST", mutation: true,
    headers: { "Content-Type": "application/json", "X-LTM-Confluence": "1" }, body: JSON.stringify(payload) }),
  confluencePrepareEditor: payload => req("/api/confluence/prepare-editor", { method: "POST",
    headers: { "Content-Type": "application/json", "X-LTM-Confluence": "1" }, body: JSON.stringify(payload) }),
  confluenceMentionUsers: usernames => req("/api/confluence/mention-users", { method: "POST",
    headers: { "Content-Type": "application/json", "X-LTM-Confluence": "1" }, body: JSON.stringify({ usernames }) }),
  confluenceUpload: (id, file, mutationId) => {
    const body = new FormData(); body.append("file", file); body.append("mutation_id", mutationId);
    return req("/api/confluence/pages/" + encodeURIComponent(id) + "/attachments", {
      method: "POST", mutation: true, headers: { "X-LTM-Confluence": "1" }, body });
  },
  confluenceSpaces: (start = 0) => req("/api/confluence/spaces?start=" + start),
  confluenceTree: (space, start = 0, refresh = false, background = false) => req("/api/confluence/tree?space=" + encodeURIComponent(space) + "&start=" + start
    + '&limit=500&background=' + background + (refresh ? '&revalidate=1' : '')),
  confluenceTreeSnapshot: space => req('/api/confluence/tree/snapshot?space=' + encodeURIComponent(space)),
  confluenceTreeFavorite: (space, ids, start) => req('/api/confluence/tree/favorite?' + new URLSearchParams({space, page_ids:ids.join(','), start, revalidate:'1'})),
  confluenceTreeBranch: (space, job) => req('/api/confluence/tree/branch?' + new URLSearchParams({ space,
    parent: job.parent, start: job.start, background: job.background ? 'true' : 'false', revalidate: '1' })),
  confluencePages: (space, parent = "", start = 0) => req("/api/confluence/pages?space=" + encodeURIComponent(space)
    + "&parent=" + encodeURIComponent(parent) + "&start=" + start),
  confluenceSearch: (query, space = "", start = 0, ancestor = "") => req("/api/confluence/search?q=" + encodeURIComponent(query)
    + "&space=" + encodeURIComponent(space) + "&start=" + start + (ancestor ? "&ancestor=" + encodeURIComponent(ancestor) : "")),
  confluenceDocument: (id, version, refresh=false, signal) => req("/api/confluence/pages/" + encodeURIComponent(id)
    + (version || refresh ? "?" + new URLSearchParams({...(version ? {version} : {}), ...(refresh ? {refresh:true} : {})}) : ""), {signal}),
  confluenceRevision: (id, version) => req("/api/confluence/pages/" + encodeURIComponent(id) + "/revision?known_version=" + version),
  // fresh: 캐시를 건너뛴다(본문 편집 시작·편집 중 충돌 감시). 평소엔 쓰지 마라 — 상류 왕복이다.
  // ★ 이때는 memo(get)를 타면 안 된다 — 프로미스 캐시가 URL 이 같다는 이유로 **늘 첫 응답**을
  //   돌려준다. 서버가 캐시를 건너뛰고 no-store 를 붙여도 여기서 막히면 아무 소용이 없다.
  ticket: (key, fresh) => {
    const u = "/api/ticket/" + encodeURIComponent(key);
    return fresh ? req(u + "?fresh=1") : get(u);
  },
  ticketBadge: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/badge"),
  userBadge: (userId) => get("/api/mention/user/" + encodeURIComponent(userId)),
  ticketAncestors: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/ancestors"),
  ticketSiblings: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/siblings"),
  // 첫 조회는 서버가 저우선순위로 만들고 202를 즉시 돌려준다. pending 응답을 memo 하면 다음
  // poll도 영원히 같은 Promise를 보므로, 이 경로만 브라우저 memo 없이 서버 캐시를 직접 확인한다.
  ticketTimeline: (key, children) => req("/api/ticket/" + encodeURIComponent(key)
                               + "/timeline?deferred=1&children=" + (children ? "1" : "0"),
                               { timeoutMs: TIMELINE_TIMEOUT_MS }),
  ticketChildren: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/children"),
  ticketRelated: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/related"),
  ticketAttachments: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/attachments"),
  ticketDocuments: (key) => get("/api/ticket/" + encodeURIComponent(key) + "/documents"),
  ticketComments: (key, freshAfter) => get("/api/issue/" + encodeURIComponent(key) + "/comments",
    freshAfter ? { freshAfter } : undefined),
  ticketCommentsComplete: (key, freshAfter) => get("/api/issue/" + encodeURIComponent(key) + "/comments/complete",
    freshAfter ? { freshAfter } : undefined),
  ticketCommentsPage: (key, startAt, signal) => req("/api/issue/" + encodeURIComponent(key)
    + "/comments/page?startAt=" + startAt + "&maxResults=20", { signal }),

  // ── 링크 걸기(관련 티켓 / 관련문서) ──
  linkTypes: () => get("/api/linktypes"),                              // 관계 선택지(캐시됨)
  linkAdd: (key, body) =>                                              // 관련 티켓
    jsonReq("/api/ticket/" + encodeURIComponent(key) + "/link", "POST", body)
      .then((r) => { evict(encodeURIComponent(key)); evict(encodeURIComponent(body.key)); return r; }),
  linkDelete: (key, linkId, other) =>
    req("/api/ticket/" + encodeURIComponent(key) + "/link/" + encodeURIComponent(linkId)
        + (other ? "?other=" + encodeURIComponent(other) : ""), { method: "DELETE" })
      .then((r) => { evict(encodeURIComponent(key)); if (other) evict(encodeURIComponent(other)); return r; }),
  documentAdd: (key, body) =>                                          // 관련문서(remote link)
    jsonReq("/api/ticket/" + encodeURIComponent(key) + "/document", "POST", body)
      .then((r) => { evict(encodeURIComponent(key)); return r; }),

  // ── 최근 열어본 항목(서버 저장 — 브라우저가 달라도 같은 목록) ──
  recent: (limit, kind) => {                                             // memo 제외(자주 바뀜)
    const p = new URLSearchParams();
    if (limit) p.set("limit", limit);
    if (kind) p.set("kind", kind);
    return req("/api/recent" + (p.size ? "?" + p.toString() : ""));
  },
  recentAdd: (item) => jsonReq("/api/recent", "POST", item),
  ticketActivity: (keys) => jsonReq("/api/tickets/activity", "POST", { keys },
    { headers: { "Content-Type": "application/json", "X-LTM-Local": "1" } }),
  ticketViewed: (key, viewedThrough) => jsonReq("/api/tickets/viewed", "POST", { key, viewedThrough },
    { headers: { "Content-Type": "application/json", "X-LTM-Local": "1" } }),
  recentClear: (url) => req("/api/recent" + (url ? "?url=" + encodeURIComponent(url) : ""),
                            { method: "DELETE" }),

  // ── 쓰기(편집) — 코멘트 작성/수정/삭제 + 이미지 첨부. 성공 후 그 티켓 memo 무효화 ──
  me: loadMe,
  // 전이 목록은 **캐시하지 않는다** — 현재 상태에 따라 매번 달라지고, 낡은 목록은 곧 400 이다.
  timetracking: () => get("/api/timetracking"),
  openExternal: (url) => jsonReq("/api/open", "POST", { url }),
  // 편집 가능 필드 — 상태에 따라 바뀌므로 캐시하지 않는다
  editmeta: (key) => req("/api/ticket/" + encodeURIComponent(key) + "/editmeta"),
  // 기본 목록(빈 질의)은 **memo** — 같은 팝업을 다시 열 때 네트워크 없이 즉시 뜬다(라벨·컴포넌트
  // 기본 추천). 질의를 치는 순간부터는 fresh(req). 쓰기(evict)·refresh 로 무효화된다.
  options: (kind, q) => { const u = "/api/options/" + kind + (q ? "?q=" + encodeURIComponent(q) : ""); return q ? req(u) : get(u); },
  updateFields: (key, body) => jsonReq("/api/ticket/" + encodeURIComponent(key) + "/fields",
                                       "PUT", body).then((r) => { evict(key); evictLists(); return r; }),
  childTypes: (key) => req("/api/options/childtypes?q=" + encodeURIComponent(key)),
  taskTypes: () => req("/api/options/tasktypes"),                       // Epic 없이 만들 최상위 타입
  // Bulk 생성 — validate 는 dry-run(쓰기 없음), create 는 서버가 다시 검증한 뒤 차례로 만든다.
  // 생성은 여러 티켓을 한꺼번에 바꾸므로 목록 memo 를 통째로 비운다(어디에 떨어질지 모른다).
  bulkValidate: (body) => jsonReq("/api/bulk/validate", "POST", body),
  bulkCreateContext: () => req("/api/bulk/create-context", { cache: "no-store" }),
  bulkCreate: (body) => jsonReq("/api/bulk/create", "POST", body, { mutation: true })
    .then((r) => { _memo.invalidateAll(); return r; }),
  createTask: (body) => jsonReq("/api/task", "POST", body, { mutation: true }).then((r) => { _memo.invalidateAll(); return r; }),
  createEpic: (body) => jsonReq("/api/epic", "POST", body, { mutation: true }).then((r) => { _memo.invalidateAll(); return r; }),
  // Epic 에 넣을 수 있는 **Task** 후보(Sub-Task 의 상위 피커). 진짜 Epic 목록은 options("epics").
  parentTaskCandidates: (q) => req("/api/parent-task-candidates?limit=25&q=" + encodeURIComponent(q || "")),
  createChild: (key, body) => jsonReq("/api/ticket/" + encodeURIComponent(key) + "/child",
                                      "POST", body, { mutation: true })
    // 만든 직후 부모의 하위 목록을 다시 받아야 한다 — memo 를 안 비우면 **늘 만들기 전 목록**이
    // 돌아온다(프로미스 캐시라 서버가 최신을 줘도 소용없다).
    .then((r) => { evict(encodeURIComponent(key)); evictLists(); return r; }),
  // 상태 전이 메뉴 — **memo**(같은 상태에선 안정적, 유휴 워밍이 재사용). 전이하면 evict(key) 로 비워진다
  // (doTransition·ticket-changed 가 key memo 를 털어 낡은 전이목록으로 400 나는 걸 막는다).
  ticketMenu: (key) => req("/api/ticket/" + encodeURIComponent(key) + "/menu"),
  cloneTicket: (key, body) => jsonReq("/api/ticket/" + encodeURIComponent(key) + "/clone", "POST", body,
    { mutation: true, timeoutMs: 18 * 60 * 1000 }).then(r => { _memo.invalidateAll(); return r; }),
  setAssignee: (key, assignee) => jsonReq("/api/ticket/" + encodeURIComponent(key) + "/assignee",
                                          "PUT", { assignee }).then((r) => { evict(key); evictLists(); return r; }),
  deleteTicket: (key, options = {}) => {
    const query = [];
    if (options.clientMutationId) query.push('clientMutationId=' + encodeURIComponent(options.clientMutationId));
    if (options.deleteSubtasks) query.push('deleteSubtasks=true');
    return req("/api/ticket/" + encodeURIComponent(key) + (query.length ? '?' + query.join('&') : ''),
      { method: "DELETE", mutation: true }).then(r => {
        for (const removed of new Set([key, ...(r.deletedKeys || [])])) forgetTicket(removed);
        evictLists(); return r;
      });
  },
  transitions: (key) => req("/api/ticket/" + encodeURIComponent(key) + "/transitions"),
  doTransition: transitionReq,                                                           // 본인 댓글 판정
  // 빈 쿼리(팝업 첫 오픈)의 기본 추천 목록은 **memo** — 담당/보고 picker 를 다시 열 때 즉시.
  // (티켓 유관자 기본 목록은 issue+comment 조회라 prod 에서 특히 느렸다.) 질의 입력 시엔 fresh.
  mentionUsers: (q, key, opts) => { const u = "/api/mention/users?q=" + encodeURIComponent(q || "")
    + (key ? "&key=" + encodeURIComponent(key) : ""); return q ? req(u, opts) : get(u); },
  personRecent: (userId, event) => {
    // Never fetch identity or prompt login just to record an optional selection hint.
    return jsonReq("/api/people/recent", "POST", { userId, event },
      { headers: { "Content-Type": "application/json", "x-ltm-local": "1" } });
  },
  linkTitle: (u) => req("/api/linktitle?u=" + encodeURIComponent(u || "")),             // 링크 뱃지 제목(og:title)
  commentCreate: (key, html, clientMutationId) =>
    jsonReq("/api/ticket/" + encodeURIComponent(key) + "/comment", "POST",
      { html, clientMutationId }, { mutation: true })
      .then((r) => { evict(encodeURIComponent(key)); return r; }),
  commentUpdate: (key, cid, html) =>
    jsonReq("/api/ticket/" + encodeURIComponent(key) + "/comment/" + encodeURIComponent(cid), "PUT", { html })
      .then((r) => { evict(encodeURIComponent(key)); return r; }),
  commentDelete: (key, cid) =>
    req("/api/ticket/" + encodeURIComponent(key) + "/comment/" + encodeURIComponent(cid), { method: "DELETE" })
      .then((r) => { evict(encodeURIComponent(key)); return r; }),
  commentSource: (key, cid) =>                                         // 수정 로드(markdown), memo 제외
    req("/api/ticket/" + encodeURIComponent(key) + "/comment/" + encodeURIComponent(cid) + "/source"),
  commentBody: (key, comment, signal) => get(commentBodyPath(key, comment), { signal }),
  // 본문/코멘트 안 index 번째 체크박스 토글 → 서버가 원본 필드의 그 체크박스만 뒤집어 저장.
  toggleCheckbox: (key, body) =>
    jsonReq("/api/ticket/" + encodeURIComponent(key) + "/checkbox", "POST", body)
      .then((r) => { evict(encodeURIComponent(key)); return r; }),
  attachmentUpload: (key, file, suppliedMutationId) => {                // multipart — Content-Type 자동
    const storageKey = "pending-upload.v1:" + String(key || "").toUpperCase() + ":"
      + [file.name || "paste.png", file.size || 0, file.lastModified || 0].join(":");
    let mutationId = suppliedMutationId || "";
    if (!mutationId) {
      try { mutationId = sessionStorage.getItem(storageKey) || ""; } catch (_) { /* noop */ }
    }
    if (!mutationId) mutationId = newMutationId("attachment");
    try { sessionStorage.setItem(storageKey, mutationId); } catch (_) { /* noop */ }
    const fd = new FormData();
    fd.append("file", file, file.name || "paste.png");
    fd.append("clientMutationId", mutationId);
    return req("/api/ticket/" + encodeURIComponent(key) + "/attachment",
               { method: "POST", body: fd, timeoutMs: 18 * 60 * 1000, mutation: true })
      .then((r) => {
        try { sessionStorage.removeItem(storageKey); } catch (_) { /* noop */ }
        evict(encodeURIComponent(key)); return r;
      }).catch((e) => {
        if (!(e && (e.uncertain || e.needLogin || e.authRecovered || e.authRecoveryPending))) {
          try { sessionStorage.removeItem(storageKey); } catch (_) { /* noop */ }
        }
        throw e;
      });
  },
  documentDelete: (key, lid) =>
    req("/api/ticket/" + encodeURIComponent(key) + "/document/" + encodeURIComponent(lid),
        { method: "DELETE" })
      .then((r) => { evict(encodeURIComponent(key)); return r; }),
  attachmentDelete: (key, aid) =>                                      // 롤백
    req("/api/ticket/" + encodeURIComponent(key) + "/attachment/" + encodeURIComponent(aid), { method: "DELETE" })
      .then((r) => { evict(encodeURIComponent(key)); return r; }),
};
