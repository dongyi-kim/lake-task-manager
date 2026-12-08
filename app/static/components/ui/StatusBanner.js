// Persistent connection toast in the shared ToastStack.
//
// 지금 보고 있는 것이 **언제 기준의 데이터인지** 말한다. 오프라인이거나 세션이 끊긴 동안에도
// 앱은 캐시로 계속 돌아가는데, 그 사실을 안 알리면 사용자는 낡은 숫자를 최신으로 믿는다.
// 화면을 막는 대신 알린다 — 막으면 아무것도 못 하고, 조용하면 잘못 믿는다.
//
//   offline        망이 안 닿는다. 사용자가 할 수 있는 건 기다리는 것뿐.
//   authenticating 망은 닿는데 세션이 없다. 로그인이 진행 중이다.
//   degraded       망은 닿지만 Jira/SSO transport 응답이 늦다. 앱 자체는 정상이다.
// 둘을 같은 말로 뭉뚱그리면 무엇을 기다려야 하는지 알 수 없다.
import { api } from "../../lib/api.js";

const POLL_MS = 8000;

export default {
  name: "StatusBanner",
  props: { suppressed: Boolean },
  data() { return { mode: "ok", lastSyncAt: null, hidden: false }; },
  computed: {
    show() { return !this.suppressed && !this.hidden && ["offline", "authenticating", "degraded"].includes(this.mode); },
    label() { return this.mode === "offline" ? "오프라인" : (this.mode === "degraded" ? "Jira 응답 지연" : "Jira 연결 확인"); },
    detail() {
      return this.mode === "offline"
        ? "연결 상태를 확인하고 있습니다. 저장된 내용은 계속 볼 수 있고, 연결되면 자동으로 갱신합니다."
        : (this.mode === "degraded"
          ? "앱은 정상 실행 중입니다. 저장된 데이터를 계속 볼 수 있고 잠시 후 자동 재시도합니다."
          : "백그라운드에서 연결을 확인합니다. 로컬 설정과 초안은 계속 사용할 수 있습니다.");
    },
    since() {
      if (!this.lastSyncAt) return "저장된 이전 데이터";
      const d = new Date(this.lastSyncAt * 1000);
      const p = (n) => String(n).padStart(2, "0");
      const today = new Date();
      const sameDay = d.toDateString() === today.toDateString();
      const t = p(d.getHours()) + ":" + p(d.getMinutes());
      return (sameDay ? "오늘 " + t : (d.getMonth() + 1) + "/" + d.getDate() + " " + t) + " 기준";
    },
  },
  mounted() {
    this._workspaceChanged = e => { this._workspaceRevision = e.detail?.revision || this._workspaceRevision; };
    window.addEventListener('workspace-config-updated', this._workspaceChanged);
    this.tick();
    this._t = setInterval(this.tick, POLL_MS);
  },
  unmounted() {
    clearInterval(this._t);
    window.removeEventListener('workspace-config-updated', this._workspaceChanged);
  },
  methods: {
    tick() {
      return api.raw("/api/status").then((s) => {
        if (!s) return;
        // The central API store baselines the first token and refreshes views on later writes.
        if (s.ticketRevision) api.ticketRevisionUpdated(s.ticketRevision);
        if (s.workspaceRevision) {
          const changed = this._workspaceRevision && this._workspaceRevision !== s.workspaceRevision;
          this._workspaceRevision = s.workspaceRevision;
          if (changed) {
            api.workspaceConfigUpdated(s.workspaceRevision);
          }
        }
        // 정상으로 돌아오면 닫아 둔 것도 다시 살린다 — 다음에 또 끊기면 알려야 하므로.
        if (s.mode === "ok") this.hidden = false;
        this.mode = s.mode || "ok";
        this.lastSyncAt = s.lastSyncAt || null;
      }).catch(() => { this.mode = "offline"; });   // 우리 서버조차 안 닿으면 오프라인이다
    },
  },
  template: `
  <div v-if="show" class="toast connection-toast connection-status" :class="mode" role="status">
    <div class="toast-body">
      <b class="toast-t">{{ label }}</b>
      <span class="connection-copy">{{ since }} · 연결되면 갱신됩니다.</span>
      <span class="connection-copy">{{ detail }}</span>
      <button class="toast-act" type="button" @click="tick">연결 다시 확인</button>
    </div>
    <button class="toast-x" type="button" @click="hidden = true" title="이 알림 닫기" aria-label="이 알림 닫기">×</button>
  </div>`,
};
