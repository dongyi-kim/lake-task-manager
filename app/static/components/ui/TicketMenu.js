// TicketMenu.js — 티켓 카드 **우클릭** 메뉴.
//
// 드래그로 상태를 옮기지 않는 이유: Jira 는 "상태를 지정" 하는 게 아니라 워크플로가 허용한
// **전이**를 실행하는 것이라, 어느 칸에 놓을 수 있는지가 티켓마다 다르다. 드래그는 "아무 데나
// 놓을 수 있다" 고 말해 놓고 놓는 순간 거절하게 된다. 메뉴는 **가능한 것만 보여 준다**.
//
// 항목이 늘면서 그룹을 나눴다. 순서는 **자주 쓰는 것부터**가 아니라 **되돌리기 쉬운 것부터**다:
//   담당자(되돌리기 쉬움) → 상태·삭제(무겁거나 못 되돌림) → 편의(아무것도 안 바꿈).
// 파괴적인 항목이 손가락이 먼저 가는 자리에 있으면 안 된다.
//
// 권한은 Jira의 실제 응답으로 확인한다. 로컬 담당자/보고자 비교로 작업을 숨기지 않는다.
import { api } from "../../lib/api.js";
import RequestNotice from './RequestNotice.js';
import { statusLabel } from "../../lib/colors.js";
import Avatar from "./Avatar.js";
import NewChildDialog from "./NewChildDialog.js";
import TransitionDialog from "./TransitionDialog.js";
import UserPickDialog from "./UserPickDialog.js";
import TicketActionDialog from "./TicketActionDialog.js";
import { confirmDoneDespiteOpenSubs } from "../../lib/doneGuard.js";

export default {
  name: "TicketMenu",
  components: { RequestNotice, Avatar, NewChildDialog, TransitionDialog, UserPickDialog, TicketActionDialog },
  data() {
    return { open: false, x: 0, y: 0, menuWidth: null, menuHeight: null, key: "", info: null, err: "",
             picked: null, pickUser: false, addChild: false, action: "", busy: "", errorOperation: 'read' };
  },
  computed: {
    mayEdit() { return this.info?.mayEdit !== false; },
    childTypes() { return (this.info && this.info.childTypes) || []; },
    isEpic() { return !!this.info && this.info.type === "Epic"; },
    assigneeId() { return (this.info && this.info.assigneeId) || ""; },
    meId() { return (this.info && this.info.me && this.info.me.id) || ""; },
    isMine() { return !!this.assigneeId && this.assigneeId === this.meId; },
    transitions() { return (this.info && this.info.transitions) || []; },
    /** 복사·공유용 = **Jira 링크**. 우리 앱 주소는 그 사람 PC에서만 열리므로 남에게 주면 안 된다.
     *  (jiraBase 가 비어 있으면 config 가 덜 채워진 것 — 그때만 앱 주소로 폴백한다) */
    jiraUrl() {
      const base = (this.info && this.info.jiraBase) || "";
      return (base || location.origin) + "/browse/" + this.key;
    },
    /** 열기용 = **우리 앱의 티켓 페이지**. '새 창에서 열기' 는 이 앱 화면을 크게 보려는 것이지
     *  Jira 로 떠나려는 게 아니다(Jira 로 가려면 복사한 링크를 쓰면 된다). */
    appUrl() { return location.origin + "/browse/" + encodeURIComponent(this.key); },
  },
  watch: {
    open(value) {
      this._menuResize?.disconnect();
      if (value) this.$nextTick(() => {
        if (this.open && this.$refs.menu) this._menuResize?.observe(this.$refs.menu);
      });
    },
  },
  mounted() {
    this._menuResize = new ResizeObserver(() => this.fitMenu());
    this._fitOnViewport = () => this.fitMenu();
    window.addEventListener('resize', this._fitOnViewport);
    window.visualViewport?.addEventListener('resize', this._fitOnViewport);
    window.visualViewport?.addEventListener('scroll', this._fitOnViewport);
    document.addEventListener("contextmenu", this._onCtx = (e) => {
      const a = e.target.closest && e.target.closest(".tkt[data-key]");
      if (!a) return;                       // 티켓 위가 아니면 브라우저 기본 메뉴를 그대로 둔다
      this._contextTarget = a;
      e.preventDefault();
      this.openAt(e.clientX, e.clientY, a.getAttribute("data-key"));
    });
    document.addEventListener("click", this._onDoc = () => {
      if (!this.picked && !this.pickUser && !this.addChild && !this.action) this.open = false;
    });
    document.addEventListener("keydown", this._onEsc = (e) => {
      if (e.key !== "Escape") return;
      if (this.addChild || this.action) return; // 입력 창이 Esc와 초안을 처리한다.
      this.open = false; this.picked = null; this.pickUser = false;
    });
  },
  unmounted() {
    this._menuResize?.disconnect();
    window.removeEventListener('resize', this._fitOnViewport);
    window.visualViewport?.removeEventListener('resize', this._fitOnViewport);
    window.visualViewport?.removeEventListener('scroll', this._fitOnViewport);
    document.removeEventListener("contextmenu", this._onCtx);
    document.removeEventListener("click", this._onDoc);
    document.removeEventListener("keydown", this._onEsc);
  },
  methods: {
    fitMenu() {
      if (!this.open) return;
      this.$nextTick(() => {
        const menu = this.$refs.menu;
        if (!menu || !this.open) return;
        const viewport = window.visualViewport;
        const left = viewport?.offsetLeft || 0, top = viewport?.offsetTop || 0;
        const width = viewport?.width || window.innerWidth;
        const height = viewport?.height || window.innerHeight;
        this.menuWidth = Math.max(0, Math.min(360, width - 16));
        this.menuHeight = Math.max(0, Math.min(560, height * .8, height - 16));
        // Measure after the viewport constraints apply, including zoom/keyboard changes.
        this.$nextTick(() => {
          if (!this.open || this.$refs.menu !== menu) return;
          const box = menu.getBoundingClientRect();
          this.x = Math.max(left + 8, Math.min(this.x, left + width - box.width - 8));
          this.y = Math.max(top + 8, Math.min(this.y, top + height - box.height - 8));
        });
      });
    },
    stLabel(s) { return statusLabel(s); },
    /** 상태 전이 선택 — 완료로 보내는데 미완료 하위가 있으면 먼저 확인(도네가드) 후 진행. */
    async pickTransition(t) {
      this.open = false;
      if (t.toCategory === "done" && !(await confirmDoneDespiteOpenSubs(this.key))) return;
      this.picked = t;
    },
    openAt(x, y, key) {
      const sequence = this._sequence = (this._sequence || 0) + 1;
      this.x = x; this.y = y;
      this.key = key; this.open = true; this.info = null; this.err = ""; this.busy = "";
      this.errorOperation = 'read';
      this.pickUser = false; this.picked = null; this.addChild = false;
      this.fitMenu();
      // 메뉴에 필요한 것(요약·권한·전이)을 **한 번에** 받는다 — 왕복이 셋이면 prod 의 단일
      // 상류 큐에서 그만큼 늦고, 그 사이 메뉴가 반쯤 빈 채로 떠 있다.
      api.ticketMenu(key)
        .then((r) => { if (sequence === this._sequence) this.info = r || {}; })
        .catch((e) => { if (sequence === this._sequence) { this.err = e; this.info = {}; } })
        .finally(() => { if (sequence === this._sequence) this.fitMenu(); });
    },
    changed(key = this.key) {
      // 바뀐 티켓만 화면에 반영한다(뷰가 스스로 조용히 다시 받는다).
      window.dispatchEvent(new CustomEvent("ticket-changed", { detail: { key } }));
    },
    /** 우클릭 → 하위 만들기 완료 — 부모 기준으로 화면 갱신(하위 목록·진척이 부모에 달려 있다). */
    onChildCreated() { this.addChild = false; this.changed(); },
    async run(what, fn) {
      const key = this.key, sequence = this._sequence;
      this.busy = what; this.err = ""; this.errorOperation = 'write';
      try { await fn(key); if (sequence === this._sequence) this.open = false; this.changed(key); }
      catch (e) { if (sequence === this._sequence) { this.open = true; this.err = e; } }
      finally { if (sequence === this._sequence) { this.busy = ""; this.fitMenu(); } }
    },
    assignTo(id) { return this.run("assign", key => api.setAssignee(key, id)); },
    onPickUser(u) { this.pickUser = false; this.assignTo(u.id); },
    removeAssignee() { return this.assignTo(""); },
    selectAction(action) { this.open = false; this.action = action; },
    closeAction() { this.action = ''; this.$nextTick(() => this._contextTarget?.focus()); },
    /** 기본 브라우저로 연다 — 앱 창은 Playwright Chromium 이라 window.open 이면 탭·즐겨찾기도
     *  없는 자동화 창이 또 뜬다. 서버가 로컬에서 도니 OS 기본 브라우저를 띄우게 한다.
     *  실패하면(서버가 못 열면) 그때 창을 연다 — 아무것도 안 열리는 것보단 낫다. */
    async openNew() {
      this.open = false;
      try {
        const r = await api.openExternal(this.appUrl);
        if (r && r.ok) return;
      } catch (e) { /* 폴백으로 간다 */ }
      window.open(this.appUrl, "_blank", "noopener");
    },
    async copyLink() {
      try { await navigator.clipboard.writeText(this.jiraUrl); this.busy = "copied"; }
      catch (e) { this.err = "복사 실패 — " + this.jiraUrl; return; }
      setTimeout(() => { this.open = false; this.busy = ""; }, 700);
    },
  },
  template: `
  <div>
    <div v-if="open" ref="menu" class="tkmenu"
         :style="{ left: x + 'px', top: y + 'px', maxWidth: menuWidth === null ? null : menuWidth + 'px',
                   minWidth: menuWidth === null ? null : Math.min(200, menuWidth) + 'px',
                   maxHeight: menuHeight === null ? null : menuHeight + 'px' }" @click.stop>
      <div class="tkm-h">
        <b>{{ key }}</b>
        <span v-if="info && info.status" class="tkm-st">{{ stLabel(info.status) }}</span>
      </div>
      <div v-if="!info" class="tkm-loading">불러오는 중…</div>
      <template v-if="key">
        <!-- 1. 담당자 — 되돌리기 쉬우므로 맨 위 -->
        <div class="tkm-g">담당자</div>
        <button class="tkm-i" aria-label="담당자 변경" :disabled="!mayEdit || !!busy" @click="pickUser = true">
          <span class="tkm-ic">👤</span>담당자 변경…
        </button>
        <button class="tkm-i" :disabled="!mayEdit || !meId || isMine || !!busy" @click="assignTo(meId)">
          <span class="tkm-ic">🙋</span>담당자 나로 지정
          <em v-if="isMine">이미 나</em>
        </button>
        <button v-if="assigneeId" class="tkm-i" :disabled="!mayEdit || !!busy" @click="removeAssignee">
          <span class="tkm-ic">🚫</span>담당자 해제
          <em>{{ info.assignee }}</em>
        </button>

        <!-- 1.5 하위 만들기 — 만들 수 있는 타입이 있을 때만(Epic→Task / Task→Sub-Task) -->
        <template v-if="childTypes.length">
          <div class="tkm-g">만들기</div>
          <button class="tkm-i" :disabled="!!busy" @click="addChild = true; open = false">
            <span class="tkm-ic">＋</span>{{ isEpic ? '하위 Task 만들기…' : 'Sub Task 만들기…' }}
          </button>
        </template>

        <!-- 2. 상태 변경 — 내 티켓이거나 매니저만 -->
        <div class="tkm-g">상태 변경</div>
        <div v-if="!mayEdit" class="tkm-note">담당자·보고자 또는 매니저만 바꿀 수 있습니다.</div>
        <template v-else>
          <button v-for="t in transitions" :key="t.id" class="tkm-i" :class="'to-' + t.toCategory"
                  :disabled="!!busy" @click="pickTransition(t)" :title="t.name">
            <span class="tkm-dot"></span>{{ t.to }}
            <em v-if="t.hasScreen" title="추가 입력이 필요합니다">…</em>
          </button>
          <div v-if="!transitions.length" class="tkm-note">가능한 전이가 없습니다.</div>
        </template>

        <div class="tkm-g">티켓 작업</div>
        <button class="tkm-i" :disabled="!!busy" @click="selectAction('clone')">티켓 복제</button>
        <button class="tkm-i danger" :disabled="!!busy || !mayEdit" @click="selectAction('delete')">티켓 삭제</button>

        <!-- 3. 편의 — 아무것도 바꾸지 않는다 -->
        <div class="tkm-g">편의</div>
        <button class="tkm-i" @click="openNew"><span class="tkm-ic">↗</span>새 창에서 열기</button>
        <button class="tkm-i" @click="copyLink">
          <span class="tkm-ic">🔗</span>Jira 링크 복사
          <em v-if="busy === 'copied'">복사됨</em>
        </button>
      </template>
      <RequestNotice :error="err" :operation="errorOperation" context="티켓 메뉴"
        :retry="errorOperation === 'read' ? () => openAt(x, y, key) : null" />
    </div>

    <UserPickDialog v-if="pickUser" :ticket="key" :current="assigneeId"
                    @close="pickUser = false" @pick="onPickUser" />
    <TicketActionDialog v-if="action" :key="action + key" :ticket-key="key" :summary="info?.summary || ''"
                        :action="action" @close="closeAction" />
    <TransitionDialog v-if="picked" :ticket="key" :transition="picked"
                      @close="picked = null" @done="picked = null; changed()" />
    <NewChildDialog v-if="addChild" :parent="key" :is-epic="isEpic" :types="childTypes"
                    :parent-due="(info && info.due) || ''"
                    @close="addChild = false" @created="onChildCreated" />
  </div>`,
};
