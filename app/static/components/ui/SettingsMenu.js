// SettingsMenu.js — 헤더 우상단 고정 설정 버튼. 클릭 시 드롭다운:
//   · SSO 상태(Jira/Confluence/Bitbucket) — **서비스별로 개별·실시간** 표시(병렬 프로브 + 폴링)
//   · **AI 에이전트 설정**(키·모델·연결 테스트) · 테마(다크/라이트) 토글 · Dev Tools · rev
// 백엔드: /api/health · /api/dev/sso/{service}(서비스별) · /api/dev/tools
import { api } from "../../lib/api.js";
import { responseFailure, userFacingFailure } from "../../lib/requestFailure.js";
import RequestNotice from "./RequestNotice.js";
import { TYPEAHEAD_PRESETS, typeaheadDelay, setTypeaheadDelay } from "../../lib/typeahead.js";
import { resetSeen } from "../../lib/guides.js";
import CacheSettingsDialog from "./CacheSettingsDialog.js";
import AgentSettingsDialog from "./AgentSettingsDialog.js";
import LocalMcpDialog from "./LocalMcpDialog.js";
import WorkspaceAdminDialog from "./WorkspaceAdminDialog.js";
import RuntimeDiagnosticsDialog from "./RuntimeDiagnosticsDialog.js";

const SERVICES = ["Jira", "Confluence", "Bitbucket"];
// 빠른 열기 전역 단축키 선택지 — run.py 가 이 spec 을 등록한다(데스크톱 앱). 기본 ctrl+alt+space.
const HOTKEYS = [
  { spec: "alt+space", label: "Alt + Space" },
  { spec: "ctrl+alt+space", label: "Ctrl + Alt + Space" },
  { spec: "ctrl+alt+j", label: "Ctrl + Alt + J" },
];

export default {
  name: "SettingsMenu",
  components: { RequestNotice, AgentSettingsDialog, CacheSettingsDialog, LocalMcpDialog, WorkspaceAdminDialog, RuntimeDiagnosticsDialog },
  props: { theme: { type: String, default: "light" } },
  emits: ["toggle-theme"],
  data() {
    return { me: null,   // 연결된 Jira 계정 표시용. 로컬 기능 접근 여부와 무관하다.
      open: false, rev: "", pinned: "", tools: null,
      guideMsg: "",     // '가이드 다시 보기' 를 누른 뒤의 짧은 확인 문구
      // 서비스별 독립 상태 — loading|ok|no|off|err. 각자 도착하는 대로 렌더된다.
      services: SERVICES.map((name) => ({ name, status: "loading", detail: "", failure: null, configured: null })),
      taMs: typeaheadDelay(),          // 자동완성 대기(ms) — 검색·문서/티켓 링크·@멘션 공통
      bbEnabled: false, bbConfigured: false, bbBusy: false,   // Bitbucket 연동(저장됨, 기본 꺼짐)
      hotkey: "ctrl+alt+space", hkBusy: false,   // 빠른 열기 단축키(저장됨)
      // 에이전트는 선택 설치라 아예 없을 수 있다 — 그때는 이유를 보여 준다.
      agentOn: false, agentWhy: "", agentDlg: false, cacheDlg: false, mcpDlg: false, workspaceDlg: false,
      diagnosticsDlg: false,
    };
  },
  computed: {
    identityFailure() {
      return this.me?.error ? responseFailure(this.me, this.me.status) : null;
    },
    agentFailure() {
      return this.agentWhy ? userFacingFailure(this.agentWhy,
        "AI 에이전트 연결 설정과 설치 상태를 확인해 주세요.", { service: "ai" }) : null;
    },
    taPresets() { return TYPEAHEAD_PRESETS; },
    hotkeys() { return HOTKEYS; },
  },
  mounted() {
    api.prefs().then((p) => { this.bbEnabled = !!p.bitbucketEnabled; this.bbConfigured = !!p.bitbucketConfigured;
      if (p.quickOpenHotkey) this.hotkey = p.quickOpenHotkey;
      this.agentOn = !!p.agentEnabled; this.agentWhy = p.agentReason || ""; })
      .catch(() => {});
    this._onDoc = (e) => {
      if (e.target?.closest?.('dialog[open]')) return;
      if (this.open && this.$el && !this.$el.contains(e.target)) this.close();
    };
    document.addEventListener("click", this._onDoc, true);
    document.addEventListener("keydown", this._onEsc = (e) => { if (e.key === "Escape" && this.open) this.close(); });
    // 로그인이 방금 성공하면(서버가 auth-ok 를 쏜다) 4초 폴링을 기다리지 말고 **즉시** 다시 확인한다.
    window.addEventListener("auth-ok", this._onAuthOk = () => {
      if (this.open) { this.loadIdentity(); this.probeAll(); }
    });
  },
  unmounted() {
    document.removeEventListener("click", this._onDoc, true);
    document.removeEventListener("keydown", this._onEsc);
    window.removeEventListener("auth-ok", this._onAuthOk);
    this._stopPoll();
  },
  methods: {
    loadIdentity() {
      // Opening local settings must not start Jira authentication for an account label.
      this.me = api.cached("/api/me") || null;
    },
    /** 본 기록을 지운다 — 다음에 해당 화면에 가면 안내가 다시 뜬다.
     *  창을 닫아 버리면 방금 지운 것이 눈에 안 보이므로, 여기서 짧게 확인만 주고 열어 둔다. */
    replayGuides() {
      resetSeen();
      this.guideMsg = "초기화했습니다 — 각 화면에서 다시 안내됩니다";
      clearTimeout(this._gt);
      this._gt = setTimeout(() => { this.guideMsg = ""; }, 3000);
    },
    toggle() { this.open ? this.close() : this.openMenu(); },
    async setBitbucket(on) {
      if (this.bbBusy) return;
      this.bbBusy = true;
      try { const p = await api.setPrefs({ bitbucketEnabled: on }); this.bbEnabled = !!p.bitbucketEnabled; }
      catch (e) { /* 실패하면 원래 값 유지 */ }
      finally { this.bbBusy = false; this.probeAll(); }
    },
    setTa(ms) { this.taMs = ms; setTypeaheadDelay(ms); },
    async setHotkey(spec) {
      if (this.hkBusy || this.hotkey === spec) return;
      const prev = this.hotkey;
      this.hkBusy = true; this.hotkey = spec;      // 낙관적 반영
      try { const p = await api.setPrefs({ quickOpenHotkey: spec }); this.hotkey = p.quickOpenHotkey || spec; }
      catch (e) { this.hotkey = prev; }            // 실패하면 되돌린다
      finally { this.hkBusy = false; }
    },
    openMenu() {
      this.open = true;
      this.loadIdentity();
      api.health().then((h) => {
        this.rev = (h && h.rev) || "";
        this.pinned = (h && h.pinned) || "";      // 고정돼 있으면 그 사실을 화면에 드러낸다
      }).catch(() => {});
      if (!this.tools) api.raw("/api/dev/tools").then((t) => { this.tools = t; }).catch(() => {});
      this.probeAll();
      this._startPoll();               // 열려 있는 동안 실시간 갱신(로그인 완료 반영)
    },
    close() { this.open = false; this._stopPoll(); },
    closeMcp() {
      this.mcpDlg = false;
      this.$nextTick(() => this.$el.querySelector(".setmenu-trig")?.focus());
    },
    closeWorkspace() {
      this.workspaceDlg = false;
      this.$nextTick(() => this.$el.querySelector(".setmenu-trig")?.focus());
    },
    closeDiagnostics() {
      this.diagnosticsDlg = false;
      this.$nextTick(() => this.$el.querySelector(".setmenu-trig")?.focus());
    },
    // 서비스별 **병렬** 프로브 — 각 응답이 오는 대로 그 행만 갱신(하나 느려도 나머지는 즉시).
    probeAll() {
      for (const svc of this.services) {
        api.raw("/api/dev/sso/" + encodeURIComponent(svc.name))
          .then((r) => {
            svc.configured = r.configured;
            svc.detail = r.detail || "";
            svc.status = r.configured === false ? "off" : (r.authenticated ? "ok" : "no");
            svc.failure = svc.status === "no"
              ? responseFailure({ ...r, error: r.detail || r.error, service: svc.name.toLowerCase() }, r.status || 401)
              : null;
          })
          .catch((e) => { svc.status = "err"; svc.detail = ""; svc.failure = e; });
      }
    },
    _startPoll() { this._stopPoll(); this._poll = setInterval(() => { if (this.open) this.probeAll(); }, 4000); },
    _stopPoll() { if (this._poll) { clearInterval(this._poll); this._poll = null; } },
    stateLabel(s) {
      return { loading: "확인 중…", ok: "인증됨", no: "미인증", off: "미설정", err: "오류" }[s.status] || "";
    },
  },
  template: `
  <div class="setmenu" :class="{ open }">
    <button class="theme-btn setmenu-trig" @click.stop="toggle"
            :title="open ? '설정 닫기' : '설정'" :aria-expanded="open">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
      <span>설정</span>
    </button>

    <div v-if="open" class="setmenu-panel" @click.stop>
      <!-- SSO 상태 (서비스별 개별·실시간) -->
      <div class="sm-sec">
        <div class="sm-h">SSO 인증</div>
        <!-- 실제 Jira에 연결된 계정. 확인 지연/실패가 로컬 설정을 막지 않는다. -->
        <div v-if="me" class="sm-who">
          <RequestNotice v-if="me.error" :error="identityFailure" context="연결된 계정" service="jira" />
          <template v-else-if="!me.known">
            <b>세션 미확인</b><span>아래에서 필요한 서비스에 로그인하세요</span>
          </template>
          <template v-else>
            <b>{{ me.id }}</b><span v-if="me.name"> · {{ me.name }}</span>
          </template>
        </div>
        <template v-for="s in services" :key="s.name"><div class="sm-row" :title="s.status === 'ok' ? s.detail : ''">
          <span class="sm-dot" :class="s.status"></span>
          <span class="sm-svc">{{ s.name }}</span>
          <span class="sm-state" :class="s.status">{{ stateLabel(s) }}</span>
        </div>
        <RequestNotice :error="s.failure" :service="s.name.toLowerCase()" :context="s.name + ' 연결 확인'" :retry="probeAll" />
        </template>
        <!-- Bitbucket 연동 — 켰을 때만 인증 순회·검색에 낀다(기본 꺼짐, 저장됨) -->
        <div class="sm-toggle-row bb-row">
          <span class="sm-tg-label">Bitbucket 연동
            <em v-if="!bbConfigured" class="sm-who-h">config 에 bitbucket.base 필요</em>
            <em v-else class="sm-who-h">켜면 인증·검색에 포함됩니다</em>
          </span>
          <button class="sm-switch" :class="{ on: bbEnabled }" role="switch" :aria-checked="bbEnabled"
                  :disabled="bbBusy || !bbConfigured" @click="setBitbucket(!bbEnabled)"
                  title="Bitbucket 연동 사용 여부"><span class="sm-knob"></span></button>
        </div>
      </div>

      <!-- 테마 (토글 스위치) -->
      <div class="sm-sec">
        <div class="sm-h">화면</div>
        <div class="sm-toggle-row">
          <span class="sm-tg-label">🌙 다크 모드</span>
          <button class="sm-switch" :class="{ on: theme === 'dark' }" role="switch"
                  :aria-checked="theme === 'dark'" @click="$emit('toggle-theme')" title="다크/라이트">
            <span class="sm-knob"></span>
          </button>
        </div>
        <!-- 자동완성 대기 — 통합검색·티켓/문서 링크·@멘션 공통. 얼마나 멈춰야 갱신할지. -->
        <div class="sm-ta">
          <div class="sm-ta-l">⌨ 자동완성 반응 속도<span class="sm-ta-ms">{{ taMs }}ms</span></div>
          <div class="sm-ta-seg">
            <button v-for="o in taPresets" :key="o.ms" :class="{ on: taMs === o.ms }"
                    @click="setTa(o.ms)" :title="o.hint">{{ o.label }}</button>
          </div>
          <div class="sm-ta-h">타이핑을 이만큼 멈추면 검색어를 갱신합니다. 느린 망에선 길게.</div>
        </div>
      </div>

      <!-- 단축키 — 빠른 열기 전역 단축키(데스크톱 앱) -->
      <div class="sm-sec">
        <div class="sm-h">단축키</div>
        <div class="sm-ta">
          <div class="sm-ta-l">⚡ 빠른 열기</div>
          <div class="sm-ta-seg">
            <button v-for="o in hotkeys" :key="o.spec" :class="{ on: hotkey === o.spec }"
                    :disabled="hkBusy" @click="setHotkey(o.spec)">{{ o.label }}</button>
          </div>
          <div class="sm-ta-h">이 조합을 누르면 앱 창이 지금 보고 있는 화면(가상 데스크톱)으로 옵니다. — 데스크톱 앱</div>
        </div>
      </div>

      <div class="sm-sec"><div class="sm-h">캐시</div>
        <button class="sm-btn" @click="cacheDlg = true; close()">표시 보존 · 갱신 간격 설정 →</button>
      </div>
      <!-- 기능 안내 — 한 번 보고 닫으면 다시 안 뜨므로, 다시 볼 길을 여기 둔다.
           (목록 자체는 lib/guides.js 가 갖는다. 지워진 안내는 여기서 되살아나지 않는다.) -->
      <div class="sm-sec">
        <div class="sm-h">기능 안내</div>
        <button class="sm-btn" @click="replayGuides">{{ guideMsg || '처음부터 다시 보기' }}</button>
      </div>

      <!-- AI 에이전트 — 키·모델·연결 테스트. 설치 안 됐으면 이유를 보인다
           ("버튼이 없다"만으로는 설치가 빠진 건지 고장인지 알 수 없다). -->
      <div class="sm-sec">
        <div class="sm-h">AI 에이전트</div>
        <button v-if="agentOn" class="sm-btn" @click="agentDlg = true; close()">설정 · 연결 테스트 →</button>
        <RequestNotice v-else-if="agentFailure" :error="agentFailure" service="ai" context="AI 에이전트" operation="write" />
        <div v-else class="sm-hint">아직 설치되지 않았습니다 — 앱을 다시 시작하세요.</div>
      </div>

      <!-- 로컬 에이전트 연결 — 모든 사용자가 자기 PC의 연결을 관리한다. -->
      <div class="sm-sec">
        <div class="sm-h">로컬 MCP</div>
        <button class="sm-btn" @click="mcpDlg = true; close()">에이전트 연결 설정 →</button>
      </div>

      <!-- 로컬 워크스페이스 설정 -->
      <div class="sm-sec">
        <div class="sm-h">워크스페이스 관리</div>
        <button class="sm-btn" @click="workspaceDlg = true; close()">인력 · WBS 관리 →</button>
      </div>

      <div class="sm-sec">
        <div class="sm-h">문제 해결</div>
        <button class="sm-btn" @click="diagnosticsDlg = true; close()">오류 기록 보기 →</button>
      </div>

      <div class="sm-sec">
        <div class="sm-h">Dev Tools</div>
        <a class="sm-btn sm-devgo" href="#/devtools" @click="close()">개발용 API 열기 →</a>
      </div>

      <div class="sm-foot">
        <span class="sm-rev" :title="pinned ? ('이 사본은 ' + pinned + ' 에 고정돼 있어 업데이트되지 않습니다'
                                              + ' — config\lake-task-manager.rev 를 latest 로 바꾸세요')
                                            : '실행 중인 버전'">rev {{ rev || '…' }}<b v-if="pinned" class="sm-pin">고정됨</b></span>
        <button class="sm-refresh" @click="probeAll" title="상태 새로고침">↻</button>
      </div>
    </div>

    <CacheSettingsDialog v-if="cacheDlg" @close="cacheDlg = false" />
    <AgentSettingsDialog v-if="agentDlg" @close="agentDlg = false" />
    <LocalMcpDialog v-if="mcpDlg" @close="closeMcp" />
    <WorkspaceAdminDialog v-if="workspaceDlg" @close="closeWorkspace" />
    <RuntimeDiagnosticsDialog v-if="diagnosticsDlg" @close="closeDiagnostics" />
  </div>`,
};
