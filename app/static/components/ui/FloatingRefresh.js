// FloatingRefresh.js — 좌하단 플로팅 '강제 새로고침' 버튼.
//
// 새로고침 버튼이 탭마다 제각각(어디는 ↻ 둘, 어디는 인라인 '강제 새로고침')이라 무엇이
// 최신 정보를 받는 동작을 하나로 통일한다. 기존 화면과 캐시는 유지한다.
//
// 각 뷰를 직접 알지 않는다(뷰는 keep-alive 로 갈아 끼워진다). 전역 이벤트로 부탁하고,
// 공통 API가 한 번 갱신을 요청하고 현재 화면의 조회가 끝나면 완료를 알린다.
//
// ★ 다시 받기 **전에 인증부터 확인**한다. 사용자가 이 버튼을 누르는 상황의 절반은 "화면이 안
//   뜬다" 인데 그 원인이 대개 끊긴 세션이다. 그대로 다시 받으면 같은 실패를 반복할 뿐이라
//   여기서 재인증까지 끝내고 받는다. 안 되면 **무엇 때문인지** 말한다 — 오프라인인지, 인증이
//   안 끝난 것인지, 앱 서버가 죽은 것인지에 따라 사용자가 할 일이 완전히 다르다.
import { api } from "../../lib/api.js";
import { pushToast } from "../../lib/toast.js";

export default {
  name: "FloatingRefresh",
  data() { return { busy: false, phase: "" }; },   // phase: '' | 'auth'(인증 중 — 말풍선 문구가 다르다)
  mounted() {
    window.addEventListener("force-refresh-done", this._done = e => { if (!this._dispatched) return; this._dispatched = false; this.busy = false; this.phase = ""; if (e.detail?.error) this._toast("error", "새로고침에 실패했습니다", e.detail.error.message); });
  },
  unmounted() {
    window.removeEventListener("force-refresh-done", this._done);
    this._authWait?.abort();
  },
  methods: {
    async go() {
      if (this.busy) return;
      this.busy = true;
      this._authWait = new AbortController();
      try {
        await this.ensureAuth();
        this.phase = "";
        this._dispatched = true;
        window.dispatchEvent(new CustomEvent("force-refresh"));
      } catch (error) {
        this.busy = false; this.phase = "";
        if (error?.name !== "AbortError") this._toast("error", "새로고침에 실패했습니다", error.message || String(error));
      }
    },

    async ensureAuth() {
      this.phase = "auth";
      // A cached healthy status cannot prove the queued request's session is
      // still valid. Keep this intent until a fresh probe/login confirms it.
      await api.waitForAuth(this._authWait.signal);
    },

    /** key 를 주어 연타해도 같은 알림이 쌓이지 않게 한다. */
    _toast(kind, title, message, timeout) {
      pushToast({ kind, title, message, timeout: timeout || 9000, key: "refresh-" + kind });
    },
  },
  template: `
  <button class="fab-refresh" :class="{ busy, auth: phase === 'auth' }" @click="go"
          :title="phase === 'auth' ? '연결·인증 확인 중 — 복구되면 새로고침을 이어갑니다'
                  : (busy ? '다시 받는 중…' : '새로고침 — 기존 화면을 유지하면서 최신 정보를 받습니다')"
          aria-label="강제 새로고침">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"
         stroke-linecap="round" stroke-linejoin="round">
      <path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 4v5h-5"/>
    </svg>
  </button>`,
};
