// MyTasksView.js — '내 Task'.
//
// 백엔드는 **사실 하나**(내 실행 원자 + 부모/동료/Epic 맥락)만 주고, 배치는 전부 여기서 한다.
// 좌측 보기 옵션 패널이 세 축을 정한다:
//
//  1) 상태 축   **폭이 정한다(옵션 아님)**. 3칼럼이 들어가면 가로축, 안 들어가면 세로축.
//               가로 = 할당됨/진행중/최근완료가 세로로 긴 칼럼(칸반). 티켓은 1차원 리스트.
//               세로 = 상태가 가로로 꽉 찬 패널로 쌓임. 티켓은 그리드.
//               WBS/Epic 섹션이 바깥에 있고, 각 섹션 안의 상태 축만 화면 폭에 따라 바뀐다.
//               ★ 두 모드 모두 상태를 **접을 수 있고**, 접힘 상태(bandClosed)를 공유한다 —
//                 창을 줄였다고 접어 둔 게 펴지면 그건 같은 화면이 아니다.
//  2) 그룹화    WBS Task / Epic = 해당 소속 안에 기존 Task+Sub-Task 묶음을 그대로 배치.
//               Task = 같은 부모로 묶기, 묶지 않음 = 모든 Task/Sub-Task를 개별 카드로.
//  3) 유관 보기 그룹 안에서 담당이 '나'인 티켓을 강조해 먼저 보여주고,
//               확장 버튼을 누르면 내가 담당이 아닌 티켓(동료 몫)도 함께 보여준다.
//
// 카드 모양은 배치와 무관하게 하나다(.mt-card) — 리스트든 그리드든 같은 것을 읽는다.
import { reactive } from "../../vendor/vue.esm-browser.prod.js";
import { api } from "../../lib/api.js";
import { retainedViewRefresh } from "../../lib/viewRefresh.js";
import TypeBadge from "../ui/TypeBadge.js";
import RequestNotice from "../ui/RequestNotice.js";
import Avatar from "../ui/Avatar.js";
import PriIcon, { priRankOf } from "../ui/PriIcon.js";
import TaskCard, { isUrgent } from "../ui/TaskCard.js";
import DueText from "../ui/DueText.js";
import TicketUpdateMark from "../ui/TicketUpdateMark.js";
import { ticketUpdateView } from "../../lib/ticketUpdateView.js";
import { observeTicketUpdates } from "../../lib/ticketUpdates.js";
import FieldEdit from "../ui/FieldEdit.js";
import AdvancedSearchDialog from "../ui/AdvancedSearchDialog.js";
import TransitionDialog from "../ui/TransitionDialog.js";
import SubtaskFoldBar from "../ui/SubtaskFoldBar.js";
import { categoryColor } from "../../lib/colors.js";
import {
  AXIS_PAGE_SIZE, BAND_FILTERS, NARROW, NO_DUE, OPTIONS, PREF_KEY, STATES, STATE_KEYS, SUB_CAP,
  TASK_RETRY_DELAYS, cloneTaskModel, epicSig, patchTaskData, reconcileTaskModel,
  resolveDefaultModule,
  taskLoadErrorKind, uniformStatusCategory, filteredTaskChildren, compactTaskCategory,
} from "../mytasks/taskModel.js";
import TASK_SECTION_TEMPLATE from "../mytasks/taskSectionTemplate.js";
import { BOARD_HEADER_TEMPLATE, OPTIONS_PANEL_TEMPLATE } from "../mytasks/taskBoardTemplate.js";
import { OPTIONS_WIDTH, OPTIONS_MIN_WIDTH, OPTIONS_MAX_WIDTH,
  optionsPanelComputed, optionsPanelMethods } from "../mytasks/taskOptionsPanel.js";
import { groupTaskSections } from "../mytasks/taskGrouping.js";
import { DUE_FILTER_OPTIONS, UPDATE_FILTER_OPTIONS, isUnrankedPriority, priorityOptions as buildPriorityOptions,
  matchTaskDisplayFilters } from "../mytasks/taskDisplayFilters.js";
import { hydrateTaskGroups } from "../mytasks/taskHydration.js";
import TaskFindBar from "../mytasks/TaskFindBar.js";
import taskFindMixin from "../mytasks/taskFindMixin.js";
import { pushToast } from "../../lib/toast.js";
import { vocBadgeSegs, vocStripTitle } from "../../lib/voc.js";
import { confirmDoneDespiteOpenSubs } from "../../lib/doneGuard.js";

export { reconcileTaskModel, resolveDefaultModule, uniformStatusCategory } from "../mytasks/taskModel.js";

export default {
  name: "MyTasksView",
  mixins: [retainedViewRefresh(function () { return this.hardRefresh(); }, { localChanges: false }), ticketUpdateView, taskFindMixin],
  components: { RequestNotice, TypeBadge, Avatar, TaskCard, PriIcon, DueText, FieldEdit, AdvancedSearchDialog, TransitionDialog,
                SubtaskFoldBar, TicketUpdateMark, TaskFindBar },
  data() {
    return {
      model: null, loading: false, err: "", streamError: null, streamActive: false, retryPending: false,
      actionError: null, actionOperation: "read", actionContext: "", actionMessage: "", childSync: {},
      streamAxes: {
        todo: { state: "loading", chunks: 0 },
        inprogress: { state: "loading", chunks: 0 },
        done: { state: "loading", chunks: 0 },
      },
      streamProgress: { done: 0, total: 0 },
      // 카드 드래그 상태변경 — 드래그 중이면 {key,title,cat,x,y,zone}. zone = 커서 아래 드랍영역(상태 k | null).
      drag: null,
      dragTrx: null,        // 드랍한 전이에 필수 입력이 있으면 TransitionDialog 로 채운다 {ticket, transition}
      // 폭이 정한다(사용자 선택 아님). 좁으면 v(세로) — 화면이 답을 알고 있다.
      axis: window.matchMedia(NARROW).matches ? "v" : "h",
      groupBy: "sub",       // wbs | epic | sub (Task) | none; 기존 저장값 sub 유지
      optionsClosed: window.matchMedia(NARROW).matches,
      optionsWidth: OPTIONS_WIDTH, optionsViewportWidth: window.innerWidth,
      // 하위(Sub-Task) 보기 — **화면 전체에 하나**. collapsed | mine | all.
      // 전에는 그룹마다 버튼을 달아 개별로 바꿨는데, 그룹이 열 개면 열 번 눌러야 원하는 상태가 되고
      // 지금 무엇이 펼쳐져 있는지도 카드마다 달라 한눈에 안 잡혔다. 보기 방식은 화면의 성격이지
      // 그룹 하나하나의 속성이 아니다.
      subView: "mine",
      bandClosed: {},       // 전체 보드의 상태 열/밴드 접힘 { todo|inprogress|done: true }
      // 좌측 퀵필터 — 세 세그먼트(담당자/보고자/모듈) + 고급 검색. 각 세그먼트는 [버튼][우측 선택]
      // 으로, 버튼이 그 스코프를 켜고 우측 선택(사람 picker / 모듈 콤보)이 대상을 정한다. Default = '나'.
      scope: "assignee",    // assignee | reporter | module | jql
      moduleSel: "",        // 선택한 모듈명("" = 내 모듈 전체) — 사용자 선택은 포커스 떠나도 유지
      moduleSelExplicit: false, // false면 /api/me 도착 후 첫 소속 모듈을 기본값으로 적용
      assigneeSel: null,    // {id, name}  null = 나
      reporterSel: null,    // {id, name}  null = 나
      jqlText: "",          // 고급 검색 JQL(직접 입력 또는 빌더가 채움)
      advOpen: false,       // 고급 검색 다이얼로그 열림
      me: null,             // /api/me — modules(내 모듈)·allModules·manager
      gClosed: {},          // Task+SubTask 그룹 개별 접힘 { groupKey: true }
      openFilter: "all",    // 할당됨 축: all | 2w   (서버 질의 조건)
      progFilter: "all",    // 진행 중 축: all | 1m  (기본 모두 — 지금 하는 일을 숨기지 않는다)
      doneFilter: "1w",     // 완료 축 기간: 1w | 1m (서버 질의 조건)
      priorityFilter: "",  // 실제 Jira 우선순위 이름 — 추가 조회 없는 표시 필터
      dueFilter: "",       // calm | soon | overdue | none; 빈 값은 전체
      updateFilter: "all", // yes | no | all — 확인 상태만 로컬에서 필터링
      axisPage: { todo: AXIS_PAGE_SIZE, inprogress: AXIS_PAGE_SIZE, done: AXIS_PAGE_SIZE },
      sort: "due",
      busy: false,
      // Epic 필터 — **가릴 버킷**만 담는다(비어 있으면 전부 표시). 새로 나타난 Epic 은
      // 여기 없으니 기본 표시된다. 버킷 키 = Epic 키, 소속 없음은 "__none__".
      epicHidden: {},
      // Project 필터 — jira.yml search 에 등록된 프로젝트는 **기본 체크**, 그 외는 **기본 언체크**.
      // projPref[proj] = true(보임)|false(숨김) 은 사용자가 명시적으로 토글한 것만 담는다(없으면 기본 규칙).
      projPref: {},
      projOpen: false,
      // 수정으로 **현재 퀵필터에서 이탈**한 티켓 키 — 네트워크 재조회 없이 즉시 숨긴다(다음 실 로딩에 초기화).
      excluded: {},
      // Task+SubTask 그룹별 '완료 하위 더 보기' 펼침 { groupKey: true } — 일시 상태(저장 안 함).
      subOpen: {},          // Task 별 하위 펼침(일시 상태 — 화면을 떠나면 접힌다)
    };
  },
  watch: {
    ticketUpdatesRevision() {
      // Unread changes can rerender only TaskCard (the all filter has no read-state
      // dependency). Reapply find outlines after that child class binding is patched.
      if (this.findOpen) this.$nextTick(() => this.paintFind());
    },
    rawCards: { immediate: true, handler(cards) { observeTicketUpdates(cards.concat(this.groups)); } },
  },
  mounted() {
    this.loadPrefs();
    // 모듈 필터 셀렉터용 — 내 모듈/전체 모듈. 태스크 로딩과 병렬(부팅 안 막음).
    // 최초 조회가 인증 전이라 실패해도 auth-ok 에서 다시 받아, 모듈 목록만 영구히 비는 일을 막는다.
    this.refreshMe();
    this.load();
    // 창 크기가 바뀌면 축도 따라간다(리사이즈·모니터 전환·창 분할).
    // 상태 전이 등으로 티켓이 바뀌면 **이 뷰만** 조용히 다시 받는다. 카드가 새 상태의 열로
    // 알아서 옮겨 간다(상태·담당·해결이 한꺼번에 바뀌므로 카드 하나만 손대는 것보다 안전하고,
    // 화면을 다시 그리는 것보다 가볍다 — 스크롤·펼침·옵션이 그대로 남는다).
    // 티켓 수정 알림. 로컬 카드는 먼저 갱신하되 목록 membership은 서버가 다시 판정한다.
    // Parent/SubTask 보강까지 끝난 정본에서 **수정한 그 티켓만** 확인해야, 비동기 보강 중 잠깐
    // 빠진 유관 티켓을 '필터에서 제외'로 잘못 안내하지 않는다.
    this._onChanged = (e) => {
      const detail = (e && e.detail) || {};
      const view = detail.view || null;
      const changedKey = String((view && view.key) || detail.key || "").trim().toUpperCase();
      const wasVisible = this._taskModelHasKey(changedKey);
      // LTM에서 Epic 자체를 수정하면 서버 전용 캐시는 즉시 무효화된다. 같은 화면에서 유지하는
      // 기존 이름은 유지하고 해당 key를 다시 확인한다.
      if (changedKey && this._epicMetaKnown?.has(changedKey)) {
        (this._epicMetaPending || (this._epicMetaPending = new Set())).add(changedKey);
      }
      // 바뀐 필드는 **즉시** 화면에 반영한다(상태·담당이 눈앞에서 바뀌게).
      if (view) this._applyEditLocally(view);
      if (!this._refreshActive) { this._refreshDirty = true; return; }
      // ★ 목록에서 빠질지는 **서버가 판정한다.** 예전엔 클라가 흉내 냈는데, 이 목록에 있던
      //   이유가 그 티켓의 필드만으로는 알 수 없는 경우가 있다 — 이를테면 부모 Task 는
      //   '내가 하위를 담당해서' 걸려 있는데, 부모 담당자를 같은 모듈 다른 사람으로 바꾸면
      //   그 필드만 보고 '이탈' 로 단정해 **부모와 하위가 통째로 사라졌다**(리포트된 버그).
      //   순서만 바뀌면 될 일에 티켓을 잃는 쪽이 훨씬 나쁘다 — 판정은 목록을 만든 쪽에 맡긴다.
      this._dropModelCache();
      const refreshed = this.load({ quiet: true, awaitHydration: true });
      const refreshSeq = this._loadSeq;
      refreshed.then(() => {
        // 사용자가 그 사이 다른 필터를 골랐거나 더 새 조회가 시작됐으면 옛 판정을 버린다.
        if (refreshSeq !== this._loadSeq || !changedKey || !wasVisible) return;
        if (!this._taskModelHasKey(changedKey)) this._toastExcluded([changedKey]);
      });
    };
    window.addEventListener("ticket-changed", this._onChanged);
    // 재인증(auth-ok) 후 — 세션이 끊긴 채 실패했던 조회를 다시 받는다(그대로 두면 '목록 없음'
    // 으로 굳어 새로고침해야만 떴다). 서버 캐시는 안 비운다(가벼운 재조회).
    window.addEventListener("auth-ok", this._authok = () => {
      if (this._refreshActive === false) { this._refreshDirty = true; return; }
      this.refreshMe();
      // 성공한 leaf는 서버 cache에서 즉시 재사용되고 인증 때문에 실패한 leaf만 Jira를 다시 탄다.
      // 이미 보이는 카드도 유지해, 재로그인이 전체 목록 재로딩처럼 보이지 않게 한다.
      if (!this._resumeChildHydration()) this.load({ quiet: true });
    });
    window.addEventListener('workspace-config-updated', this._workspaceUpdate = async () => {
      if (this._refreshActive === false) { this._refreshDirty = true; return; }
      this._dropModelCache();
      const seq = this._loadSeq;
      await this.refreshMe();
      if (seq === this._loadSeq) this.load({ quiet: true });
    });
    this._mq = window.matchMedia(NARROW);
    this._onMq = () => this.updateBoardAxis();
    this._mq.addEventListener ? this._mq.addEventListener("change", this._onMq)
                              : this._mq.addListener(this._onMq);
    if (typeof ResizeObserver !== "undefined") {
      this._boardResize = new ResizeObserver(() => this.updateBoardAxis());
      this._boardResize.observe(this.$refs.board);
    }
    this._optionsViewport = () => {
      if (this._optionsFrame) return;
      this._optionsFrame = requestAnimationFrame(() => {
        this._optionsFrame = null;
        this.updateOptionsLayout();
      });
    };
    window.addEventListener("scroll", this._optionsViewport, { passive: true, capture: true });
    window.addEventListener("resize", this._optionsViewport);
    this.updateBoardAxis();
    this._bindDrag();
  },
  unmounted() {
    this._loadSeq = (this._loadSeq || 0) + 1;
    if (this._streamAbort) this._streamAbort.abort();
    if (this._taskRetryTimer) clearTimeout(this._taskRetryTimer);
    this.streamActive = false; this.retryPending = false;
    if (this._epicMetaTimer) clearTimeout(this._epicMetaTimer);
    window.removeEventListener("ticket-changed", this._onChanged);
    window.removeEventListener("auth-ok", this._authok);
    window.removeEventListener('workspace-config-updated', this._workspaceUpdate);
    this._unbindDrag && this._unbindDrag();
    this._boardResize?.disconnect();
    this._stopOptionsResize?.();
    window.removeEventListener("scroll", this._optionsViewport, true);
    window.removeEventListener("resize", this._optionsViewport);
    if (this._optionsFrame) cancelAnimationFrame(this._optionsFrame);
    if (!this._mq) return;
    this._mq.removeEventListener ? this._mq.removeEventListener("change", this._onMq)
                                 : this._mq.removeListener(this._onMq);
  },
  computed: {
    ...optionsPanelComputed,
    groups() { return (this.model && this.model.groups) || []; },
    epicMap() {
      const m = {};
      for (const e of (this.model && this.model.epics) || []) m[e.key] = e;
      return m;
    },
    states() { return STATES; },
    options() { return OPTIONS; },
    // ── 상단 퀵필터 ──
    myModules() { return (this.me && this.me.modules) || []; },
    otherModules() {
      const mine = new Set(this.myModules);
      return ((this.me && this.me.allModules) || []).filter((m) => !mine.has(m));
    },
    /** 세션 사용자 사번 — 담당자/보고자 picker 에서 '나' 판정용. */
    myId() { return (this.me && (this.me.id || this.me.name)) || ""; },
    /** 서버로 보낼 scope 문자열. 담당자/보고자는 대상이 '나'면 축약 스코프(assignee/reporter)로
     *  보내 currentUser 와 **같은 캐시 키**에 모이게 한다(특정 사람이면 assignee:<사번>). */
    apiScope() {
      if (this.scope === "module") return this.moduleSel ? "module:" + this.moduleSel : "mymodules";
      if (this.scope === "reporter") return this.reporterSel ? "reporter:" + this.reporterSel.id : "reporter";
      if (this.scope === "jql") return this.jqlText.trim() ? "jql:" + this.jqlText.trim() : "assignee";
      return this.assigneeSel ? "assignee:" + this.assigneeSel.id : "assignee";
    },
    /** 상태 열 폭 — 접힌 열은 좁은 레일만 남긴다(사라지면 되펼 자리가 없다).
     *  헤더 줄과 모든 그룹 본문이 같은 변수를 쓰므로 칼럼이 통째로 함께 움직인다. */
    gridCols() {
      if (this.states.every((st) => !this.bandOpen(st.k))) return "repeat(3, minmax(0, 1fr))";
      return this.states.map((st) => (this.bandOpen(st.k) ? "minmax(0, 1fr)" : "34px")).join(" ");
    },
    doneDays() { return (this.model && this.model.doneWindowDays) || 7; },

    /** 모든 카드(내 것 + 유관) — Epic 필터 **적용 전** 평면 목록. 필터 옵션 목록은 이걸 본다. */
    rawCards() {
      const out = [];
      for (const g of this.groups) {
        for (const a of g.atoms) out.push(this.card(a, g, true));
        for (const o of g.others) out.push(this.card(o, g, false));
      }
      return out;
    },
    /** 표시 필터를 적용한 카드 — 배치·집계는 모두 이걸 쓴다(가린 것은 개수에서도 빠진다). */
    allCards() {
      const cards = new Map(this.rawCards.filter((c) => this.cardPass(c)).map((card) => [card.key, card]));
      if (this.hasDisplayFilters) for (const group of this.groups) {
        if (group.hasSubs && this.parentMatchesAlone(group, this.taskChildren(group))) {
          const parent = this.card(group, group, !!group.mine);
          cards.set(parent.key, parent);
        }
      }
      return [...cards.values()];
    },
    hasDisplayFilters() { return !!(this.priorityFilter || this.dueFilter || this.updateFilter !== "all"); },
    dueFilterOptions() { return DUE_FILTER_OPTIONS; },
    updateFilterOptions() { return UPDATE_FILTER_OPTIONS; },
    priorityOptions() {
      // 그룹의 priRank는 자식 롤업이므로 옵션 정렬에는 부모 자신의 이름에서 구한 순위를 쓴다.
      return buildPriorityOptions(this.rawCards.concat(this.groups.map((g) => ({ ...g,
        priRank: priRankOf(g.pri) }))), this.priorityFilter);
    },
    summaryCounts() {
      // 요약은 기존과 같이 조회 스코프에 속한 티켓만 센다. 관계 맥락용 동료/부모는 더하지 않는다.
      const cards = this.allCards.filter((card) => card.mine);
      const active = cards.filter((card) => card.statusCategory !== "done");
      return { total: cards.length,
        overdue: active.filter((card) => Number.isFinite(card.dueDays) && card.dueDays < 0).length,
        today: active.filter((card) => card.dueDays === 0).length,
        week: active.filter((card) => card.dueDays > 0 && card.dueDays <= 7).length,
        done: cards.filter((card) => card.statusCategory === "done").length };
    },
    // ── Project 필터 ── (jira.yml search 등록=기본 보임 / 미등록=기본 숨김, 사용자 토글 가능)
    searchProjects() { return (this.me && this.me.searchProjects) || []; },
    /** 내 Task 에 실제로 있는 프로젝트(이슈키 접두사)들 — 등록 여부와 함께. */
    projectOptions() {
      const seen = new Set(), out = [], reg = new Set(this.searchProjects);
      for (const c of this.rawCards) {
        const p = this.projectOf(c);
        if (p && !seen.has(p)) { seen.add(p); out.push({ key: p, registered: reg.has(p) }); }
      }
      return out.sort((a, b) => a.key.localeCompare(b.key));
    },
    allProjectsShown() { return this.projectOptions.every((p) => this.projShown(p.key)); },
    anyProjectHidden() { return this.projectOptions.some((p) => !this.projShown(p.key)); },
    projFilterLabel() {
      if (this.allProjectsShown) return "전체";
      return this.projectOptions.filter((p) => this.projShown(p.key)).length + "/" + this.projectOptions.length;
    },
    /** 하단 Epic 콤보의 개별 항목 — 내 Task 에 실제로 있는 Epic 들(시그니처 컬러 포함). */
    epicOptions() {
      const seen = new Set(), out = [];
      for (const c of this.rawCards) {
        if (c.epicKey && !seen.has(c.epicKey)) {
          seen.add(c.epicKey);
          out.push({ key: c.epicKey, title: this.epicTitle(c.epicKey) || c.epicKey,
                     color: categoryColor(c.epicKey) });
        }
      }
      return out.sort((a, b) => a.title.localeCompare(b.title, "ko"));
    },
    // 사용자 VoC(=Epic 은 아니지만 논리적으로 Epic 처럼 쓰는) 버킷 — **Epic 에 안 속한 VoC** 만.
    // (Epic 이 배정된 VoC 는 그 Epic 버킷에 들어간다.)
    hasVocBucket() { return this.rawCards.some((c) => !c.epicKey && c.voc); },
    hasNoneBucket() { return this.rawCards.some((c) => !c.epicKey && !c.voc); },
    /** 필터 대상 전체 버킷(Epic 키들 + 사용자 VoC + 소속없음). '모든 Epic' 체크 상태 계산용. */
    allBuckets() {
      const ks = this.epicOptions.map((e) => e.key);
      if (this.hasVocBucket) ks.push("__voc__");
      if (this.hasNoneBucket) ks.push("__none__");
      return ks;
    },
    allEpicsShown() { return this.allBuckets.every((k) => !this.epicHidden[k]); },
    anyEpicHidden() { return this.allBuckets.some((k) => this.epicHidden[k]); },
    epicFilterLabel() {
      if (this.allEpicsShown) return "전체";
      const shown = this.allBuckets.filter((k) => !this.epicHidden[k]).length;
      return shown + "/" + this.allBuckets.length;
    },
    counts() {
      const c = { todo: 0, inprogress: 0, done: 0, related: 0 };
      for (const x of this.allCards) {
        if (!x.mine) { c.related++; continue; }
        c[x.statusCategory] = (c[x.statusCategory] || 0) + 1;
      }
      return c;
    },

    /** 화면에 그릴 목록.
     *  ★ 그룹은 **하위가 실제로 있을 때만** 만든다. Sub-Task 가 없는 Task 는 묶을 게 없으므로
     *    자기 자신만 담은 그룹 패널이 아니라 **그냥 티켓 카드**다(그게 사실에 맞는 표현이다). */
    sections() {
      if (this.groupBy === "none") return [{ key: "__all__", title: "", panels: [
        { key: "__all__", kind: "none", cards: this.visible(this.allCards) },
      ] }];
      const groups = this.groups.filter((g) => this.epicPass(g) && this.projPass(g) && !this.excluded[g.key]);
      const sections = groupTaskSections(groups, this.groupBy, this.model?.groupingMeta || {}, this.epicMap);
      const visible = sections.map((section) => ({ ...section, panels: this.taskPanelsFor(section.groups) }))
        .filter((section) => section.panels.length);
      return visible.length ? visible : [{ key: "__all__", title: "", groups: [], panels: [] }];
    },
    panels() { return this.sections.flatMap((section) => section.panels); },
    /** 상태축별 페이지 단위. 독립 Task/1축 Task는 카드 하나, 혼합 SubTask 그룹은 부모 그룹
     *  하나를 한 항목으로 센다. 그룹 안의 자식은 기존 폴더블 UI가 담당하므로 페이지가
     *  Task 경계를 잘라 부모만 보이거나 일부 자식만 사라지는 일이 없다. */
    axisEntries() {
      const out = { todo: [], inprogress: [], done: [] };
      const seen = { todo: new Set(), inprogress: new Set(), done: new Set() };
      const add = (axis, id) => {
        if (!seen[axis].has(id)) { seen[axis].add(id); out[axis].push(id); }
      };
      for (const panel of this.panels) {
        const split = this.byState(panel.cards || []);
        if (panel.kind === "none" || panel.kind === "solo") {
          for (const state of this.states) for (const card of split[state.k]) {
            add(state.k, "card:" + card.key);
          }
          continue;
        }
        for (const state of this.states) {
          const pendingParent = panel.group && (panel.group.childrenPending || panel.emptyFiltered)
            && this.parentState(panel) === state.k;
          if (split[state.k].length || pendingParent) add(state.k, "panel:" + panel.key);
        }
      }
      return out;
    },
    axisVisibleEntries() {
      const out = {};
      for (const state of this.states) {
        out[state.k] = new Set(this.axisEntries[state.k].slice(0, this.axisPage[state.k]));
      }
      if (this.findActive && out[this.findActive.category]) {
        out[this.findActive.category].add(this.findActive.entryId);
      }
      return out;
    },
  },
  methods: {
    ...optionsPanelMethods,
    /** 세션 사용자와 모듈 디렉토리를 Task 본문과 독립적으로 받는다.
     *  선택 이력이 없으면 첫 소속 모듈을 기본으로 잡고, 모듈 필터가 활성화된 상태라면
     *  먼저 시작한 전체 모듈 요청을 즉시 취소해 새 기본 모듈로 전환한다. */
    async refreshMe() {
      const seq = this._meSeq = (this._meSeq || 0) + 1;
      try {
        const me = await api.me();
        if (seq !== this._meSeq) return;
        const before = this.apiScope;
        this.me = me || null;
        const resolved = resolveDefaultModule(this.moduleSel, this.moduleSelExplicit,
          (this.me && this.me.modules) || [], (this.me && this.me.allModules) || []);
        this.moduleSel = resolved.selected;
        this.moduleSelExplicit = resolved.explicit;
        if (resolved.changed) this.savePrefs();
        if (this.scope === "module" && before !== this.apiScope) this.load();
      } catch (e) { /* Task 본문 로딩과 독립 — 인증 복귀 때 다시 시도한다 */ }
    },
    _emptyTaskModel() {
      return {
        scope: this.apiScope, openFilter: this.openFilter, progFilter: this.progFilter,
        doneFilter: this.doneFilter, doneWindowDays: this.doneFilter === "1m" ? 30 : 7,
        groups: [], epics: [], counts: this._groupCounts([]), streamComplete: false,
      };
    },
    _cacheModel(cache, key, model) {
      cache[key] = model;
      const keys = Object.keys(cache);
      if (keys.length > 12) delete cache[keys[0]];
    },
    axisState(key) { return (this.streamAxes[key] || {}).state || "loading"; },
    axisLoading(key) { return ["loading", "retrying"].includes(this.axisState(key)); },
    axisPending(key) { return this.axisState(key) !== "done"; },
    axisDegraded(key) { return this.axisState(key) === "degraded"; },
    axisLoadText(key) {
      const state = this.axisState(key), chunks = this.axisChunks(key);
      if (state === "retrying") return "실패한 티켓 재시도 중";
      if (state === "degraded") return "일부 티켓을 불러오지 못함";
      return chunks ? chunks + "차 반영" : "수집 중";
    },
    axisEmptyText(key) {
      if (this.axisDegraded(key)) return "일부 티켓을 불러오지 못했습니다";
      if (this.axisLoading(key)) return "완료되는 티켓부터 표시합니다";
      return "해당 상태의 티켓 없음";
    },
    _markPendingAxes(state, errorKind) {
      this.streamAxes = Object.fromEntries(STATES.map((axis) => {
        const current = this.streamAxes[axis.k] || { chunks: 0 };
        return [axis.k, current.state === "done" ? current : {
          state, chunks: current.chunks || 0, errorKind,
        }];
      }));
    },
    axisChunks(key) { return (this.streamAxes[key] || {}).chunks || 0; },
    _applyEpicMetadata(epics, cache) {
      const rows = (epics || []).filter((epic) => epic && epic.key && epic.title);
      if (!rows.length) return;
      const known = this._epicMetaKnown || (this._epicMetaKnown = new Map());
      const attempts = this._epicMetaAttempts || (this._epicMetaAttempts = new Map());
      for (const epic of rows) {
        known.set(epic.key, Object.assign({}, epic, { pending: false }));
        attempts.delete(epic.key);
      }
      const patch = (model) => {
        if (!model) return model;
        for (const epic of (model.epics || [])) {
          const meta = known.get(epic.key);
          if (meta && (epic.title !== meta.title || epic.pending)) {
            Object.assign(epic, meta, { pending: false });
          }
        }
        model.epicsPending = (model.epics || []).some((epic) => !!epic.pending);
        return model;
      };
      for (const modelKey of Object.keys(cache || {})) cache[modelKey] = patch(cache[modelKey]);
    },
    _settleMissingEpicMetadata(keys, cache) {
      const missing = new Set(keys || []);
      if (!missing.size) return;
      const patch = (model) => {
        if (!model) return model;
        for (const epic of (model.epics || [])) {
          if (missing.has(epic.key)) Object.assign(epic, {
            title: epic.title || epic.key, pending: false, unavailable: true,
          });
        }
        model.epicsPending = (model.epics || []).some((epic) => !!epic.pending);
        return model;
      };
      for (const modelKey of Object.keys(cache || {})) cache[modelKey] = patch(cache[modelKey]);
    },
    _scheduleEpicMetadataFlush(cache) {
      if (this._refreshActive === false) { this._refreshDirty = true; return; }
      const pending = this._epicMetaPending || new Set();
      if (!pending.size || this._epicMetaTimer || this._epicMetaBusy) return;
      const attempts = this._epicMetaAttempts || new Map();
      const delay = Math.min(...Array.from(pending).map((key) => {
        const attempt = Number(attempts.get(key)) || 0;
        return attempt ? TASK_RETRY_DELAYS[attempt - 1] : 40;
      }));
      this._epicMetaTimer = setTimeout(() => {
        this._epicMetaTimer = null; this._flushEpicMetadata(cache);
      }, delay);
    },
    _queueEpicMetadata(model, cache) {
      const known = this._epicMetaKnown || (this._epicMetaKnown = new Map());
      const ready = [], pending = this._epicMetaPending || (this._epicMetaPending = new Set());
      const inflight = this._epicMetaInflight || (this._epicMetaInflight = new Set());
      for (const epic of (model && model.epics) || []) {
        if (!epic || !epic.key) continue;
        if (epic.title && epic.title !== epic.key && !epic.pending) {
          known.set(epic.key, epic); continue;
        }
        if (known.has(epic.key)) ready.push(known.get(epic.key));
        else if (!inflight.has(epic.key)) pending.add(epic.key);
      }
      this._applyEpicMetadata(ready, cache);
      this._scheduleEpicMetadataFlush(cache);
    },
    async _flushEpicMetadata(cache) {
      const pending = this._epicMetaPending || new Set();
      if (this._epicMetaBusy || !pending.size) return;
      const keys = Array.from(pending).slice(0, 100);
      const inflight = this._epicMetaInflight || (this._epicMetaInflight = new Set());
      keys.forEach((key) => { pending.delete(key); inflight.add(key); });
      this._epicMetaBusy = true;
      let rows = [];
      try {
        const result = await api.myTasksEpicMeta(keys, true);
        rows = (result && result.epics) || [];
        this._applyEpicMetadata(rows, cache);
      } catch (e) { /* 카드/JQL 스트림은 Epic 메타 조회 실패와 독립적으로 계속 동작한다 */ }
      finally {
        const resolved = new Set(rows.filter((epic) => epic && epic.key && epic.title)
          .map((epic) => epic.key));
        const attempts = this._epicMetaAttempts || (this._epicMetaAttempts = new Map());
        const exhausted = [];
        for (const key of keys) {
          if (resolved.has(key)) continue;
          const attempt = (Number(attempts.get(key)) || 0) + 1;
          if (attempt <= TASK_RETRY_DELAYS.length) {
            attempts.set(key, attempt);
            pending.add(key);
          } else {
            attempts.delete(key);
            exhausted.push(key);
          }
        }
        this._settleMissingEpicMetadata(exhausted, cache);
        keys.forEach((key) => inflight.delete(key));
        this._epicMetaBusy = false;
        this._scheduleEpicMetadataFlush(cache);
      }
    },
    _scheduleTaskRetry(cacheKey, attempt) {
      if (this._taskRetryTimer) clearTimeout(this._taskRetryTimer);
      this.retryPending = false;
      const delay = TASK_RETRY_DELAYS[attempt - 1];
      if (delay === undefined) return false;
      this.retryPending = true;
      this._taskRetryTimer = setTimeout(() => {
        this._taskRetryTimer = null;
        this.retryPending = false;
        if (this._activeCacheKey !== cacheKey) return;
        if (!this._refreshActive) { this._refreshDirty = true; return; }
        // 성공 leaf는 strict cache hit다. 이 quiet stream은 실패해 cache가 생기지 않은 leaf만
        // upstream에서 다시 받고, 현재 카드/스크롤/폴딩 상태는 그대로 둔다.
        this.load({ quiet: true, retryAttempt: attempt });
      }, delay);
      return true;
    },
    /** The axes exist before the first upstream result.  The server owns cumulative
     *  append/dedup/sort/statistics; this client only accepts a newer authoritative snapshot. */
    async load(opts) {
      opts = opts || {};
      this.streamError = null;
      const key = this.apiScope + "|" + this.openFilter + "|" + this.progFilter + "|" + this.doneFilter;
      const retryAttempt = Math.max(0, Number(opts.retryAttempt) || 0);
      if (this._taskRetryTimer) {
        clearTimeout(this._taskRetryTimer);
        this._taskRetryTimer = null;
      }
      this.retryPending = false;
      if (this._axisPageKey !== key) {
        this._axisPageKey = key;
        this.resetAxisPages();
      }
      const cache = this._mcache || (this._mcache = {});
      if (this._streamAbort) this._streamAbort.abort();
      const controller = this._streamAbort = new AbortController();
      this.streamActive = true;
      const seq = this._loadSeq = (this._loadSeq || 0) + 1;
      // Global seq switches the visible filter immediately.  Per-key generation additionally
      // fences two overlapping loads of the *same* filter, where both otherwise alias cache[key].
      const cacheGenerations = this._taskCacheGenerations || (this._taskCacheGenerations = {});
      const cacheGeneration = cacheGenerations[key] = (cacheGenerations[key] || 0) + 1;
      const requestToken = (window.crypto && window.crypto.randomUUID)
        ? window.crypto.randomUUID() : Date.now().toString(36) + "-" + seq;
      this._activeRequestToken = requestToken;
      this.childSync = {};
      this._childRun = null;
      let lastSequence = -1, receivedFinal = false;
      let streamHadAuthFailure = false;
      let streamHadOtherFailure = false;
      const failedAxes = new Map();
      let hydrationPromise = null;
      const cached = cache[key];
      let preserveVisible = !!(opts.quiet && this.model && this._activeCacheKey === key);
      // 새 필터는 이전 필터 카드를 남기지 않는다. 같은 필터의 완료/부분 캐시만 즉시 재사용한다.
      if (cached) this.model = cached;
      else if (!preserveVisible) this.model = this._emptyTaskModel();
      else cache[key] = this.model;
      this._activeCacheKey = key;
      // Stream callbacks can already be buffered when AbortController switches to another load.
      // Work on a request-owned snapshot so an old callback never mutates cache[key]/visible state
      // through their shared alias. Same-filter supersession is fenced by its key generation.
      let streamModel = reactive(cloneTaskModel(cache[key] || this.model));
      const streamGenerationCurrent = () => this._taskCacheGenerations
        && this._taskCacheGenerations[key] === cacheGeneration;
      this._queueEpicMetadata(this.model, cache);
      if (!preserveVisible) {
        this.streamAxes = {
          todo: { state: "loading", chunks: 0 },
          inprogress: { state: "loading", chunks: 0 },
          done: { state: "loading", chunks: 0 },
        };
        this.streamProgress = { done: 0, total: 0 };
      }
      this.loading = false;
      this.err = "";
      if (Object.keys(this.excluded).length) this.excluded = {};   // 실 로딩이면 클라 이탈표시 초기화(목록이 새로 정확)
      try {
        await api.myTasksStream({ scope: this.apiScope, openFilter: this.openFilter,
          progFilter: this.progFilter, doneFilter: this.doneFilter, requestToken }, (event) => {
          if (event.type !== "snapshot" || event.contract !== "task-snapshot.v1"
              || event.requestToken !== requestToken) return;
          const eventSequence = Number(event.sequence);
          if (!Number.isInteger(eventSequence) || eventSequence <= lastSequence) return;
          lastSequence = eventSequence;
          if (event.displayOnly) {
            // A persisted preview is display evidence, never a membership/hydration result.
            if (!preserveVisible && event.model && seq === this._loadSeq && streamGenerationCurrent()) {
              this.model = reactive(cloneTaskModel(event.model));
              streamModel = this.model;
              preserveVisible = true;
            }
            return;
          }
          if (event.done && event.model) receivedFinal = true;

          const progress = event.progress || {};
          const active = seq === this._loadSeq && this._activeRequestToken === requestToken;
          if (active && !preserveVisible) this.streamProgress = {
            done: progress.completed || 0, total: progress.total || 0,
          };

          const completedLeaves = (event.completedLeaves && event.completedLeaves.length)
            ? event.completedLeaves : (event.completedLeaf ? [event.completedLeaf] : []);
          if (active && completedLeaves.length) {
            const axes = Object.assign({}, this.streamAxes);
            for (const completed of completedLeaves) {
              if (!completed.axis || !axes[completed.axis]) continue;
              if (completed.status === "success") {
                const prior = axes[completed.axis].state;
                axes[completed.axis] = {
                  // quiet retry에서 이미 완료된 축은 다시 로딩처럼 보이지 않는다. 같은 축의 다른
                  // leaf가 먼저 실패했다면 뒤의 성공 leaf가 그 실패 표시를 덮어서도 안 된다.
                  state: failedAxes.has(completed.axis) ? prior : (prior === "done" ? "done" : "loading"),
                  chunks: axes[completed.axis].chunks + 1,
                };
                continue;
              }
              if (completed.status !== "error") continue;
              const kind = (completed.error && completed.error.kind) || "other";
              // 권한 오류는 토스트/무한 spinner 없이 best-effort로 끝낸다. 인증/transport는
              // 성공적인 빈 축으로 가장하지 않고 재인증·부분 retry 대상으로 남긴다.
              if (kind === "permission" || kind === "unavailable") {
                axes[completed.axis] = {
                  state: "done", chunks: axes[completed.axis].chunks, unavailable: true,
                };
                continue;
              }
              failedAxes.set(completed.axis, kind);
              axes[completed.axis] = {
                state: kind === "auth" ? "degraded" : "retrying",
                chunks: axes[completed.axis].chunks,
                errorKind: kind,
              };
            }
            this.streamAxes = axes;
          }

          if (active) for (const error of (event.partialErrors || [])) {
            const kind = (error && error.kind) || "other";
            if (kind === "permission") continue;     // Jira 권한 제외는 정상 best-effort 결과
            // Parent별 sync가 이 exact membership만 다시 받는다. 전체 필터 스트림까지 재실행하면
            // 성공 leaf를 다시 조립하고 동일 실패를 두 경로에서 동시에 재시도하게 된다.
            if (error && error.phase === "child-membership") continue;
            if (kind === "auth") streamHadAuthFailure = true;
            else streamHadOtherFailure = true;
            const notices = this._streamErrorNotices || (this._streamErrorNotices = new Set());
            const noticeKey = requestToken + ":" + kind;
            if (notices.has(noticeKey)) continue;
            notices.add(noticeKey);
            if (kind === "auth") window.dispatchEvent(new CustomEvent("need-login"));
            // transient 재시도 중간에는 같은 토스트를 반복하지 않는다. 최초 안내와 최종 실패만 보인다.
            if (kind === "other" && retryAttempt > 0) continue;
            this.streamError = { ...error, errorKind: kind, partial: true };
          }

          // Quiet mutation refresh keeps the complete visible model until a fully usable final
          // snapshot. A transient/auth partial must not make previously visible cards disappear
          // while its failed leaf is waiting for retry. Permission-only best-effort finals may apply.
          const finalUsable = event.done && !streamHadAuthFailure && !streamHadOtherFailure;
          if (event.replace !== false && event.model && (!preserveVisible || finalUsable)
              && streamGenerationCurrent()) {
            const next = Object.assign({}, event.model, { streamComplete: !!event.done, displayOnly: false });
            // Quiet current refreshes may patch the still-visible model at the final usable
            // snapshot to preserve card DOM identity. Every other case remains request-owned.
            const target = active && preserveVisible ? this.model : streamModel;
            const reconciled = reconcileTaskModel(target, next);
            streamModel = reconciled;
            this._cacheModel(cache, key, reconciled);
            // 새 snapshot은 Epic을 key-only로 보낼 수 있다. 먼저 known metadata를 cache에
            // 다시 입힌 뒤 그 정본을 화면에 넣어야, 이미 알던 이름이 "확인 중"으로 되돌아가지 않는다.
            this._queueEpicMetadata(reconciled, cache);
            if (active && this.model !== reconciled) this.model = reconciled;
          }

          if (active && event.done) {
            if (!preserveVisible || finalUsable) {
              hydrationPromise = this._hydrateModel(
                cache[key], seq, key, cache, cacheGeneration, requestToken);
            }
            let scheduled = false;
            if (streamHadOtherFailure && !streamHadAuthFailure) {
              scheduled = this._scheduleTaskRetry(key, retryAttempt + 1);
              if (!scheduled) this.streamError = { partial: true, errorKind: "other", message: "일부 Task를 계속 불러오지 못했습니다." };
            }
            const axes = {};
            for (const state of STATES) {
              const current = this.streamAxes[state.k] || { state: "loading", chunks: 0 };
              const failure = failedAxes.get(state.k);
              axes[state.k] = failure ? {
                state: failure !== "auth" && scheduled ? "retrying" : "degraded",
                chunks: current.chunks || 0,
                errorKind: failure,
              } : { state: "done", chunks: current.chunks || 0 };
            }
            this.streamAxes = axes;
          }
        }, controller.signal);
        if (!receivedFinal) throw new Error("Task 동기화가 완료되기 전에 연결이 종료되었습니다.");
      }
      catch (e) {
        if (controller.signal.aborted || seq !== this._loadSeq) return;
        const kind = taskLoadErrorKind(e);
        if (kind === "auth") {
          window.dispatchEvent(new CustomEvent("need-login"));
          this.err = e;
          this._markPendingAxes("degraded", kind);
        } else if (kind === "permission") {
          // Jira 권한 제외는 카드별 best-effort와 동일하게 침묵 처리하고 spinner를 끝낸다.
          this._markPendingAxes("done", kind);
        } else if (this._scheduleTaskRetry(key, retryAttempt + 1)) {
          this.err = "";
          this._markPendingAxes("retrying", kind);
          this.streamError = e;
        } else {
          this.err = e;
          this._markPendingAxes("degraded", kind);
        }
      }
      finally {
        if (seq === this._loadSeq && this._streamAbort === controller) {
          this._streamAbort = null; this.streamActive = false;
        }
      }
      // 화면은 progressive snapshot을 계속 그린다. 이 대기는 수정 후 membership 토스트처럼
      // 완전한 Parent/SubTask 정본이 필요한 호출자에게만 load 완료 시점을 늦춘다.
      if (opts.awaitHydration && hydrationPromise) await hydrationPromise;
    },
    _groupCounts(groups) {
      const seen = new Set(), atoms = [];
      for (const group of groups || []) for (const atom of group.atoms || []) {
        if (!seen.has(atom.key)) { seen.add(atom.key); atoms.push(atom); }
      }
      return {
        total: atoms.length,
        overdue: atoms.filter((atom) => atom.statusCategory !== "done" && atom.dueDays !== null
          && atom.dueDays !== undefined && atom.dueDays < 0).length,
        today: atoms.filter((atom) => atom.statusCategory !== "done" && atom.dueDays === 0).length,
        week: atoms.filter((atom) => atom.statusCategory !== "done" && atom.dueDays > 0 && atom.dueDays <= 7).length,
        done: atoms.filter((atom) => atom.statusCategory === "done").length,
        noDue: atoms.filter((atom) => atom.dueDays === null || atom.dueDays === undefined).length,
      };
    },
    _resumeChildHydration() {
      const run = this._childRun;
      if (!run || !Object.values(this.childSync).includes("waiting-auth") || !this.model?.streamComplete
          || !this.states.every((st) => this.axisState(st.k) === "done")) return false;
      if (run.resuming) return true;
      run.resuming = true;
      run.promise.finally(() => {
        if (this._childRun !== run || this._activeRequestToken !== run.requestToken) return;
        // Another in-flight request can report the expired session while this run settles.
        const keys = Object.keys(this.childSync).filter((key) => this.childSync[key] === "waiting-auth");
        if (!keys.length) return;
        this._hydrateModel(this.model, run.seq, run.cacheKey, run.cache,
          run.cacheGeneration, run.requestToken, keys);
      });
      return true;
    },
    _hydrateModel(model, seq, cacheKey, cache, cacheGeneration, requestToken, keys) {
      const syncId = model && model.syncId;
      if (!syncId) return Promise.resolve();
      const current = () => this._taskCacheGenerations?.[cacheKey] === cacheGeneration;
      const active = () => current() && this._loadSeq === seq
        && this._activeRequestToken === requestToken && this.model?.syncId === syncId;
      const run = { seq, cacheKey, cache, cacheGeneration, requestToken };
      this._childRun = run;
      const notified = new Set();
      run.promise = hydrateTaskGroups({ model, keys,
        loadGroup: (id, key) => api.myTasksGroup(id, key),
        isCurrent: current, canStart: active,
        publish: (working) => {
          if (!current()) return;
          cache[cacheKey] = working;
          this._queueEpicMetadata(working, cache);
          if (active()) this.model = working;
        },
        onStates: (states) => { if (active()) this.childSync = { ...this.childSync, ...states }; },
        onFailure: (_key, kind, error) => {
          if (notified.has(kind)) return;
          notified.add(kind);
          if (kind === "auth") window.dispatchEvent(new CustomEvent("need-login"));
          if (active()) this.streamError = error || { partial: true, errorKind: kind, message: "일부 SubTask를 불러오지 못했습니다." };
        },
      });
      return run.promise;
    },
    childSyncState(group) {
      if (!group.childrenPending) return group.childrenLoaded ? "complete" : "unavailable";
      if (this.childSync[group.key]) return this.childSync[group.key];
      return this._streamAbort && this.states.some((st) => this.axisLoading(st.k)) ? "queued" : "paused";
    },
    /** 티켓이 바뀌면 클라이언트 모델 캐시는 낡는다 — 통째로 비운다(서버 mt: 캐시도 같은 이유로 무효화). */
    _dropModelCache() { this._mcache = {}; this._taskCacheGenerations = {}; },
    _taskModelHasKey(key) {
      if (!key) return false;
      for (const group of this.groups || []) {
        if (group.key === key) return true;
        if ((group.atoms || []).some((row) => row.key === key)) return true;
        if ((group.others || []).some((row) => row.key === key)) return true;
      }
      return false;
    },
    /** 티켓 수정 알림을 화면에 **즉시** 반영 — 로컬 카드의 필드만 갱신한다.
     *  목록에서 빼는 판정은 하지 않는다(서버가 한다 — _onChanged 주석 참고). */
    _applyEditLocally(f) {
      const key = f.key;
      const upd = (n) => {
        if (!n || n.key !== key) return 0;
        const wasDone = n.statusCategory === "done";
        if (f.statusCategory) n.statusCategory = f.statusCategory;
        if ("status" in f) n.status = f.status;
        if ("resolved" in f) n.resolved = f.resolved;
        if ("assigneeId" in f) n.assigneeId = f.assigneeId;
        if ("reporterId" in f) n.reporterId = f.reporterId;
        if (f.components) n.components = f.components;
        const isDone = n.statusCategory === "done";
        return wasDone === isDone ? 0 : (isDone ? 1 : -1);
      };
      for (const g of (this.model && this.model.groups) || []) {
        let doneDelta = 0;
        for (const row of (g.atoms || [])) doneDelta += upd(row);
        for (const row of (g.others || [])) doneDelta += upd(row);
        upd(g);
        if (doneDelta && Number.isFinite(Number(g.kidsDone))) {
          g.kidsDone = Math.max(0, Math.min(Number(g.kidsTotal) || 0,
            Number(g.kidsDone) + doneDelta));
          g.pct = g.kidsTotal ? Math.round(g.kidsDone * 100 / g.kidsTotal) : 0;
        }
      }
    },
    _toastExcluded(keys) {
      const label = keys.length === 1 ? keys[0] : keys.length + "개 티켓";
      pushToast({ kind: "info", icon: "↪", title: "현재 필터에서 제외",
                  message: label + " — 수정으로 이 목록 조건에 더는 맞지 않아 숨겼습니다.", timeout: 5000 });
    },
    async hardRefresh() {
      if (this.busy) return;
      this.busy = true;
      this._dropModelCache();
      try {
        this._epicMetaAttempts = new Map();
        await this.load({ quiet: true });
        const pending = this._epicMetaPending || (this._epicMetaPending = new Set());
        for (const epic of this.model?.epics || []) if (epic.key) pending.add(epic.key);
        this._scheduleEpicMetadataFlush(this._mcache);
      }
      catch (e) { this.err = e; }
      finally { this.busy = false; }
    },
    /** 옵션 하나 바꾸기. reload 옵션은 JQL 조건이라 바꾸면 다시 받는다
     *  (서버 질의 자체가 달라지므로 클라이언트에서 걸러낼 수 있는 게 아니다). */
    setOpt(o, v) {
      if (this[o.key] === v) return;
      this[o.key] = v;
      this.resetAxisPages();
      this.savePrefs();
      if (o.reload) this.load();
    },
    hintOf(o) { const cur = o.opts.find((x) => x.k === this[o.key]); return cur ? cur.hint : o.label; },
    /** 세그먼트 버튼 — 그 스코프를 켠다. 우측 선택(사람/모듈)은 **유지**(포커스 떠나도 안 바뀜). */
    setScope(s) {
      if (this.scope === s) return;
      this.scope = s;
      this.savePrefs(); this.load();
    },
    /** 담당자 picker(FieldEdit local)에서 고름 → 담당자 스코프. 빈 값 또는 **나**를 고르면
     *  '나'(null)로 둬 currentUser 와 같은 캐시 키로 모이게 한다. */
    pickAssignee(id, u) {
      this.assigneeSel = (!id || id === this.myId) ? null : { id, name: (u && (u.display || u.name)) || id };
      this.scope = "assignee"; this.savePrefs(); this.load();
    },
    pickReporter(id, u) {
      this.reporterSel = (!id || id === this.myId) ? null : { id, name: (u && (u.display || u.name)) || id };
      this.scope = "reporter"; this.savePrefs(); this.load();
    },
    /** 모듈 콤보 — '내 모듈 전체'(__all__)면 moduleSel 비움, 아니면 특정 모듈. **모듈 스코프로 전환**.
     *  선택은 moduleSel 에 남아 포커스가 떠나도 유지된다. */
    onModulePick(v) {
      this.moduleSel = (!v || v === "__all__") ? "" : v;
      this.moduleSelExplicit = true;
      this.scope = "module"; this.savePrefs(); this.load();
    },
    /** 고급 검색 — JQL 입력/빌더 결과로 검색 실행. 비어 있으면 '나(담당)'로 폴백. */
    runJql() {
      this.scope = this.jqlText.trim() ? "jql" : "assignee";
      this.savePrefs(); this.load();
    },
    onAdvApply(jql) {           // 빌더 다이얼로그가 만든 JQL 을 입력창에 채우고 바로 검색
      this.jqlText = jql || "";
      this.advOpen = false;
      this.runJql();
    },
    /** Task+SubTask 그룹 개별 접기/펴기. '모두 접기'도 하단바 한 번으로 다시 열 수 있다. */
    isGroupClosed(panel) {
      if (!panel) return true;
      if (this.findOpens(panel)) return false;
      if (Object.prototype.hasOwnProperty.call(this.gClosed, panel.key)) return !!this.gClosed[panel.key];
      return panel.mode === "collapsed";
    },
    toggleGroup(panel) {
      if (!panel) return;
      this.gClosed = Object.assign({}, this.gClosed, { [panel.key]: !this.isGroupClosed(panel) });
      this.savePrefs();
    },

    /** 이 카드/그룹의 필터 버킷 — Epic 키, 없으면 사용자 VoC("__voc__"), 그것도 아니면 "__none__". */
    bucketOf(x) {
      const ek = (x && (x.epicKey || x.epic)) || null;
      if (ek) return ek;
      return x && x.voc ? "__voc__" : "__none__";
    },
    /** Epic 필터 — 이 카드/그룹의 버킷이 가려지지 않았는가. */
    epicPass(x) { return !this.epicHidden[this.bucketOf(x)]; },
    unrankedPriority: isUnrankedPriority,
    displayPass(card) {
      return matchTaskDisplayFilters(card, this.priorityFilter, this.dueFilter,
        this.priorityOptions.find(option => option.k === this.priorityFilter)?.rank)
        && (this.updateFilter === "all" || this.isUnread(card) === (this.updateFilter === "yes"));
    },
    cardPass(card) {
      return !this.excluded[card.key] && this.epicPass(card) && this.projPass(card) && this.displayPass(card);
    },
    setDisplayFilter(field, value) {
      const options = field === "priorityFilter" ? [{ k: "" }, ...this.priorityOptions]
        : field === "dueFilter" ? DUE_FILTER_OPTIONS : field === "updateFilter" ? UPDATE_FILTER_OPTIONS : [];
      if (!options.some((option) => option.k === value) || this[field] === value) return;
      this[field] = value;
      this.resetAxisPages();
      this.savePrefs();
    },
    toggleEpic(k) {
      const h = Object.assign({}, this.epicHidden);
      if (h[k]) delete h[k]; else h[k] = true;
      this.epicHidden = h; this.resetAxisPages(); this.savePrefs();
    },
    /** '모든 Epic' — 다 보이면 전부 가리고, 아니면 전부 보인다(가림 초기화). */
    toggleAllEpics() {
      if (this.allEpicsShown) {
        const h = {}; for (const k of this.allBuckets) h[k] = true; this.epicHidden = h;
      } else { this.epicHidden = {}; }
      this.resetAxisPages(); this.savePrefs();
    },

    /** 이슈키 접두사 = 프로젝트 키(DL-1234 → DL). */
    projectOf(x) { const k = (x && x.key) || ""; const i = k.indexOf("-"); return i > 0 ? k.slice(0, i) : k; },
    /** 이 프로젝트가 보이는가 — 사용자 토글이 있으면 그것, 없으면 기본(등록=보임/미등록=숨김). */
    projShown(p) {
      if (Object.prototype.hasOwnProperty.call(this.projPref, p)) return !!this.projPref[p];
      return this.searchProjects.includes(p);
    },
    /** Project 필터 — 이 카드/그룹의 프로젝트가 보이는가. */
    projPass(x) { return this.projShown(this.projectOf(x)); },
    toggleProj(p) {
      this.projPref = Object.assign({}, this.projPref, { [p]: !this.projShown(p) });
      this.resetAxisPages(); this.savePrefs();
    },
    /** '모든 Project' — 다 보이면 전부 숨기고, 아니면 전부 보인다. */
    toggleAllProjects() {
      const want = !this.allProjectsShown;
      const pref = Object.assign({}, this.projPref);
      for (const p of this.projectOptions) pref[p.key] = want;
      this.projPref = pref; this.resetAxisPages(); this.savePrefs();
    },

    /** 옵션은 브라우저에 남긴다 — 매번 같은 배치로 맞추는 건 화면이 할 일이지 사람이 할 일이 아니다.
     *  값 검증까지 하는 이유: 옵션 목록이 바뀌면 저장된 옛 값이 어디에도 없는 상태가 되고,
     *  그러면 select 가 빈 채로 뜨고 필터는 이상하게 걸린다. */
    loadPrefs() {
      let saved = null;
      try { saved = JSON.parse(localStorage.getItem(PREF_KEY) || "null"); } catch (e) { saved = null; }
      if (!saved) return;
      if (typeof saved.optionsClosed === "boolean") this.optionsClosed = saved.optionsClosed;
      if (Number.isFinite(saved.optionsWidth)) {
        this.optionsWidth = Math.round(Math.max(OPTIONS_MIN_WIDTH, Math.min(OPTIONS_MAX_WIDTH, saved.optionsWidth)));
      }
      if (typeof saved.priorityFilter === "string" && saved.priorityFilter.length <= 256
          && (saved.priorityFilter === "__none__"
            || (saved.priorityFilter.startsWith("name:") && saved.priorityFilter.slice(5).trim()))) {
        this.priorityFilter = saved.priorityFilter;
      }
      if (DUE_FILTER_OPTIONS.some((option) => option.k === saved.dueFilter)) this.dueFilter = saved.dueFilter;
      if (UPDATE_FILTER_OPTIONS.some((option) => option.k === saved.updateFilter)) this.updateFilter = saved.updateFilter;
      for (const o of OPTIONS) {
        if (o.opts.some((x) => x.k === saved[o.key])) this[o.key] = saved[o.key];
      }
      // 표시 범위와 상태 열 접힘은 공통 보기 옵션으로 기억한다.
      for (const f of Object.values(BAND_FILTERS)) {
        if (f.opts.some((x) => x.k === saved[f.key])) this[f.key] = saved[f.key];
      }
      if (saved.bandClosed && typeof saved.bandClosed === "object") {
        this.bandClosed = Object.assign({}, saved.bandClosed);
      }
      if (saved.epicHidden && typeof saved.epicHidden === "object") {
        this.epicHidden = Object.assign({}, saved.epicHidden);
      }
      // 상단 퀵필터(연관성/모듈)는 OPTIONS 밖이라 따로 복원한다.
      if (["assignee", "reporter", "module", "jql"].includes(saved.scope)) this.scope = saved.scope;
      if (typeof saved.moduleSel === "string") this.moduleSel = saved.moduleSel;
      // 구버전 저장값에는 explicit 표식이 없다. 실제 모듈명이 있으면 사용자 선택으로 보존하고,
      // 빈 값은 옛 기본값이었으므로 새 "첫 소속 모듈" 기본 정책으로 한 번 마이그레이션한다.
      if (typeof saved.moduleSelExplicit === "boolean") this.moduleSelExplicit = saved.moduleSelExplicit;
      else this.moduleSelExplicit = !!saved.moduleSel;
      if (saved.assigneeSel && saved.assigneeSel.id) this.assigneeSel = saved.assigneeSel;
      if (saved.reporterSel && saved.reporterSel.id) this.reporterSel = saved.reporterSel;
      if (typeof saved.jqlText === "string") this.jqlText = saved.jqlText;
      if (saved.gClosed && typeof saved.gClosed === "object") this.gClosed = Object.assign({}, saved.gClosed);
      if (saved.projPref && typeof saved.projPref === "object") this.projPref = Object.assign({}, saved.projPref);
    },
    savePrefs() {
      const out = { bandClosed: this.bandClosed, epicHidden: this.epicHidden, gClosed: this.gClosed,
                    optionsClosed: this.optionsClosed, optionsWidth: this.optionsWidth,
                    priorityFilter: this.priorityFilter, dueFilter: this.dueFilter, updateFilter: this.updateFilter,
                    scope: this.scope, moduleSel: this.moduleSel, moduleSelExplicit: this.moduleSelExplicit,
                    projPref: this.projPref,
                    assigneeSel: this.assigneeSel, reporterSel: this.reporterSel, jqlText: this.jqlText };
      for (const o of OPTIONS) out[o.key] = this[o.key];
      for (const f of Object.values(BAND_FILTERS)) out[f.key] = this[f.key];
      try { localStorage.setItem(PREF_KEY, JSON.stringify(out)); } catch (e) { /* 사파리 프라이빗 등 */ }
    },

    /** 원자/동료 티켓 → 카드. mine 이면 강조 대상이다. */
    card(t, g, mine) {
      // Sub-Task 에 마감이 없으면 **부모 Task 의 마감**을 쓴다. 실무에서 마감은 보통 부모에만
      // 걸리고 하위는 비워 두는데, 그걸 '마감 없음' 으로 두면 실제로는 부모와 같은 날 끝나야 할
      // 일이 안 급한 것처럼 보인다. 다만 빌려 온 값이므로 dueInherited 로 표시해 구분한다.
      const own = t.dueDays !== null && t.dueDays !== undefined;
      const inherit = !own && t.key !== g.key && g.dueDays !== null && g.dueDays !== undefined;
      const next = Object.assign({}, t, {
        mine,
        // Group rank is a child rollup; a parent's display/filter uses its own priority.
        priRank: t.key === g.key && g.hasSubs ? priRankOf(t.pri) : t.priRank,
        parent: g,
        epicKey: t.epic || g.epic || null,
        due: inherit ? g.due : t.due,
        dueDays: inherit ? g.dueDays : t.dueDays,
        dueInherited: inherit,
        // 그룹 자체가 카드인 경우(하위 없는 단독 Task)와 하위 카드 구분
        isGroupSelf: t.key === g.key,
      });
      // rawCards/panels computed가 다시 계산돼도 모든 TaskCard에 새 object prop을 넘기지 않는다.
      // 원본 티켓 proxy + 부모/내것 여부별 reactive wrapper를 재사용하고 실제 값이 달라진
      // wrapper만 patch한다. 따라서 한 티켓 수정이 화면의 모든 TaskCard update로 번지지 않는다.
      const cache = this._cardCache || (this._cardCache = new WeakMap());
      let variants = cache.get(t);
      if (!variants) { variants = new Map(); cache.set(t, variants); }
      const variant = g.key + "\u0000" + (mine ? "mine" : "related");
      let current = variants.get(variant);
      if (!current) {
        current = reactive(next);
        variants.set(variant, current);
      } else {
        patchTaskData(current, next);
      }
      return current;
    },
    /** 1축 Task의 폴더블 panel만 더한 wrapper도 부모 카드별로 유지한다.
     *  다른 Task가 바뀌어 panel 계산이 다시 돌아도 동일한 compact 카드 DOM은 건드리지 않는다. */
    compactCard(card, panel) {
      const cache = this._compactCardCache || (this._compactCardCache = new WeakMap());
      const next = Object.assign({}, card, { compactPanel: panel });
      let current = cache.get(card);
      if (!current) {
        current = reactive(next);
        cache.set(card, current);
      } else {
        patchTaskData(current, next);
      }
      return current;
    },
    /** 그룹이 아닌(=하위 없는) 카드 묶음용 — 기본은 내 담당만, '유관 기본 펼침' 이면 전부.
        '모두 접기' 는 하위에만 걸리는 말이라 여기선 '내 것만' 과 같게 둔다 — 접을 하위가 없다. */
    visible(cards) {
      return this.sorted(this.subView === "all" ? cards : cards.filter((c) => c.mine));
    },
    /** 이 상태 칸에 붙는 표시 범위 정의(없으면 null). 진행 중은 기간 개념이 없다 — 지금 하는 일이다. */
    bandFilter(k) { return BAND_FILTERS[k] || null; },
    bandRangeLabel(k) { return BAND_FILTERS[k]?.opts.find((o) => o.k === this.opt(k))?.label || ""; },
    /** 그 칸의 현재 값 */
    opt(k) { const f = BAND_FILTERS[k]; return f ? this[f.key] : null; },
    setBandFilter(k, v) {
      const f = BAND_FILTERS[k];
      if (!f || this[f.key] === v) return;
      this[f.key] = v;
      this.resetAxisPages();
      this.savePrefs();
      this.load({ quiet: true });          // 서버 질의 조건이라 다시 받아야 한다
    },
    dueOf(c) { return (c.dueDays === null || c.dueDays === undefined) ? NO_DUE : c.dueDays; },
    sorted(cards) {
      const by = this.sort;
      // Epic 기준은 **Epic 으로 모으고 그 안에서 우선순위 → 마감**이다. Epic 으로 묶어 보는
      // 이유가 '이 Epic 에서 뭐부터 하지' 라서, 묶기만 하고 안이 뒤죽박죽이면 볼 이유가 없다.
      // Epic 없음은 맨 뒤로 — 소속이 없는 건 소속들 사이에 끼워 넣을 자리가 없다.
      const ep = (c) => (c.epicKey ? (this.epicTitle(c.epicKey) || c.epicKey) : "￿");
      const byPri = (a, b) => a.priRank - b.priRank || this.dueOf(a) - this.dueOf(b);
      const byDue = (a, b) => this.dueOf(a) - this.dueOf(b) || a.priRank - b.priRank;
      const cmp = by === "epic" ? ((a, b) => ep(a).localeCompare(ep(b), "ko") || byPri(a, b))
                : by === "pri" ? byPri : byDue;
      return cards.slice().sort((a, b) => cmp(a, b) || (a.key < b.key ? -1 : 1));
    },
    /** 패널 정렬 키 — 그 안에서 가장 급한 내 카드가 순서를 정한다(급한 게 위/앞으로).
     *  ★ 카드와 **같은 1·2차 규칙**을 쓴다. 1차만 보면 마감이 같은 그룹들의 순서가 우선순위와
     *    무관하게 흔들려, 그룹 안 카드는 제대로 정렬됐는데 그룹끼리는 아닌 상태가 된다. */
    rankOf(cards) {
      const mine = cards.filter((c) => c.mine);
      const pool = mine.length ? mine : cards;
      if (!pool.length) return [NO_DUE, 9];
      const due = Math.min(...pool.map((c) => this.dueOf(c)));
      const pri = Math.min(...pool.map((c) => c.priRank));
      return this.sort === "pri" ? [pri, due] : [due, pri];
    },
    taskPanelsFor(groups) {
      // 하위가 있는 Task 를 **위로**, 하위 없는 단독 Task 묶음을 아래로.
      // 단독 묶음은 서로 아무 관계 없는 티켓을 담는 자루라 그 '순위'(가장 급한 카드)는 사실상
      // 전체 최솟값이 된다 → 다른 그룹과 같이 정렬하면 언제나 맨 위를 차지한다. 순위 경쟁은
      // 실제 묶음(그룹)끼리만 시키고, 자루는 자리를 고정한다.
      // Epic 필터: 그룹은 부모·자식이 같은 Epic 을 공유하므로 그룹의 버킷으로 통째로 거른다.
      const grouped = groups
        .filter((g) => g.hasSubs && this.epicPass(g) && this.projPass(g) && !this.excluded[g.key])
        .map((g) => this.taskPanel(g))
        // A matching child keeps its parent as context. A matching parent never broadens children.
        // Incomplete groups remain until hydration can determine whether any child matches.
        .filter((p) => !this.hasDisplayFilters || p.cards.length || this.parentMatchesAlone(p.group, { shown: p.cards })
          || p.group.childrenLoaded !== true || p.group.childrenPending || p.group.childrenUnavailable);
      // 가로축에서 모든 Sub-Task 가 한 상태인 Task 는 그룹 패널이 아니다. 하위 없는 Task 와
      // 같은 마지막 카드 목록으로 보내 폭·위치·정렬을 완전히 공유하고, 하위 목록만 카드 아래에 붙인다.
      // 단, 어느 열에 놓일지는 Sub-Task 상태가 아니라 **부모 Task 자신의 상태**가 정한다.
      // 세로축이거나 부모 상태 열을 접었으면 기존 그룹 표현을 유지한다.
      const compact = this.axis === "h" ? grouped.filter((p) => this.compactStatus(p)) : [];
      const out = grouped.filter((p) => !compact.includes(p))
        .sort((a, b) => a.rank[0] - b.rank[0] || a.rank[1] - b.rank[1]);
      const solo = this.soloPanel(
        groups.filter((g) => !g.hasSubs && this.epicPass(g) && this.projPass(g) && !this.excluded[g.key]),
        compact,
      );
      if (solo) out.push(solo);
      return out;
    },
    sectionCount(section, state) {
      const groups = new Set((section.groups || this.groups).map((group) => group.key));
      return this.allCards.filter((card) => groups.has(card.parent?.key || card.key)
        && (!state || card.statusCategory === state) && (this.subView === "all" || card.mine)).length;
    },
    sectionPageVisible(section) {
      return !section.title || section.panels.some((panel) => panel.kind === "task"
        ? this.panelPageVisibleAny(panel) : this.states.some((state) => this.pagedCards(panel, state.k).length));
    },
    taskChildren(g) {
      return filteredTaskChildren(
        g.atoms.map((a) => this.card(a, g, true)),
        g.others.map((a) => this.card(a, g, false)), this.subView,
        (c) => this.cardPass(c));
    },
    parentMatchesAlone(g, children) {
      // mine describes assignee/module relevance, not membership in the date/JQL query.
      // Missing membership in an older snapshot must not promote a context-only parent.
      return this.hasDisplayFilters && g.queryMatched === true
        && g.childrenLoaded === true && !g.childrenPending && !g.childrenUnavailable
        && !children.shown.length && (g.mine || this.subView === "all")
        && this.cardPass(this.card(g, g, !!g.mine));
    },
    taskPanel(g) {
      const mode = this.subView;
      const { all, own: mineCards, shown } = this.taskChildren(g);
      // 하단바는 현재 펼쳐 둔 범위와 무관하게 실제 Sub-Task 담당자를 모두 보여 준다.
      // 부모 담당자는 부모 카드에 이미 있으므로 중복하지 않는다.
      const assignees = [];
      const seenAssignees = new Set();
      for (const card of all) {
        const id = card.assigneeId || "";
        const name = card.assignee || "";
        if (!id && !name) continue;
        const identity = id || name;
        if (seenAssignees.has(identity)) continue;
        seenAssignees.add(identity);
        assignees.push({ id, name: name || id });
      }
      return {
        key: g.key, kind: "task", group: g, syncState: this.childSyncState(g),
        title: g.title, epicKey: g.epic,
        mode, mineCount: mineCards.length, allCount: all.length, assignees,
        // 1컬럼 모드의 부모는 별도 축약 UI 가 아니라 단독 Task 와 같은 TaskCard 를 그대로 쓴다.
        parentCard: this.card(g, g, !!g.mine),
        cards: this.sorted(shown),
        emptyFiltered: g.childrenLoaded === true && shown.length === 0,
        // 접기/페이지 제한 전의 필터 결과만 판정한다. 부모 상태와도 일치해야 축소한다.
        singleStatus: uniformStatusCategory(shown),
        rank: this.rankOf(all),
      };
    },
    /** 하위 없는 Task 들과 1축 Task 들을 같은 카드 목록으로 모은 덩어리(그룹 패널이 아니다). */
    soloPanel(gs, compactPanels = []) {
      const cards = [];
      for (const g of gs) {
        for (const a of g.atoms) {
          const card = this.card(a, g, true);
          if (this.cardPass(card)) cards.push(card);
        }
        for (const ot of g.others) {
          const card = this.card(ot, g, false);
          if (this.cardPass(card)) cards.push(card);
        }
      }
      const vis = this.visible(cards);
      // 단독 Task 처럼 취급하므로 열 배치도 부모 Task 자신의 상태를 그대로 쓴다. Sub-Task의
      // 공통 상태는 1컬럼 전환 여부와 아래 하위 목록에만 쓰며 부모 상태를 덮어쓰지 않는다.
      for (const p of compactPanels) {
        vis.push(this.compactCard(p.parentCard, p));
      }
      if (!vis.length) return null;
      return { key: "__solo__", kind: "solo", cards: this.sorted(vis), rank: this.rankOf(cards) };
    },
    /** 패널의 카드를 상태별로 나눈다 — 상태 축이 가로든 세로든 이 함수를 쓴다. */
    byState(cards) {
      const m = { todo: [], inprogress: [], done: [] };
      for (const c of cards) (m[c.statusCategory] || m.todo).push(c);
      return m;
    },
    resetAxisPages() {
      this.axisPage = { todo: AXIS_PAGE_SIZE, inprogress: AXIS_PAGE_SIZE, done: AXIS_PAGE_SIZE };
    },
    axisEntryCount(k) { return (this.axisEntries[k] || []).length; },
    axisShown(k) { return Math.min(this.axisPage[k] || AXIS_PAGE_SIZE, this.axisEntryCount(k)); },
    axisHidden(k) { return Math.max(0, this.axisEntryCount(k) - this.axisShown(k)); },
    moreBand(k) {
      this.axisPage = Object.assign({}, this.axisPage, {
        [k]: (this.axisPage[k] || AXIS_PAGE_SIZE) + AXIS_PAGE_SIZE,
      });
    },
    pagedCards(panel, k) {
      const visible = this.axisVisibleEntries[k] || new Set();
      return this.byState(panel.cards || [])[k].filter((card) => visible.has("card:" + card.key));
    },
    panelPageVisible(panel, k) {
      return (this.axisVisibleEntries[k] || new Set()).has("panel:" + panel.key);
    },
    panelPageVisibleAny(panel) {
      return this.states.some((state) => this.panelPageVisible(panel, state.k));
    },
    /** 가로축의 1컬럼 버전. 부모 상태 열이 접혔으면 부모 정보가 찌그러지지 않게 기존 전폭으로 둔다. */
    compactStatus(p) {
      const category = compactTaskCategory(p);
      // Layout/search membership must not depend on the temporary find reveal.
      return category && !this.bandClosed[category] ? category : null;
    },
    parentState(p) {
      const value = p?.group?.statusCategory;
      return STATE_KEYS.has(value) ? value : "todo";
    },
    /**
     * 하위가 많은 Task 는 카드가 세로로 길어져 목록을 훑기 어렵다 — 접어 둔다.
     *
     * **어느 한 상태라도** SUB_CAP 을 넘으면 그 Task 가 접기 대상이 되고, 그때부터는
     * **모든 상태에 같은 규칙**이 걸린다(각 칸 SUB_CAP 개까지). 예전엔 완료 칸만, 그것도
     * '다른 칸 중 큰 쪽' 기준으로 잘랐다 — 진행중이 스무 개인 Task 는 손도 못 댔고, 자르는
     * 기준이 칸마다 달라 왜 여기만 잘렸는지 설명하기 어려웠다. 하나의 수로 통일한다.
     *
     * 펼침은 **Task 단위 하나**다(칸마다 따로 열지 않는다) — 하위를 펼쳐 볼 땐 대개 전부를
     * 보려는 것이고, 칸별로 열고 닫게 하면 지금 무엇이 접혀 있는지 사람이 추적해야 한다.
     */
    foldable(p) {
      const bs = this.byState(p.cards);
      return bs.todo.length > SUB_CAP || bs.inprogress.length > SUB_CAP || bs.done.length > SUB_CAP;
    },
    /** 접힘과 무관하게 이 칸이 **원래 넘쳤나** — 펼친 뒤 '접기' 를 그 칸에 두려고 쓴다. */
    overflowed(p, k) { return this.byState(p.cards)[k].length > SUB_CAP; },
    /** 이 칸에서 접혀 안 보이는 개수(0 이면 이 칸엔 더보기 버튼이 없다). */
    cellHidden(p, k) {
      if (!this.foldable(p)) return 0;
      return Math.max(0, this.byState(p.cards)[k].length - SUB_CAP);
    },
    toggleSub(key) { this.subOpen = Object.assign({}, this.subOpen, { [key]: !this.subOpen[key] }); },
    /**
     * 상태 칸에 그릴 카드 — **자르지 않고 전부 준다.**
     * 잘라내기는 CSS(.fold-peek)가 한다: 여섯 번째가 흐려지며 잘리고 그 뒤는 사라진다.
     * "뒤에 더 있다" 를 잘린 카드가 말해 주는데, JS 로 미리 잘라 버리면 보여 줄 카드가 없다
     * (첨부·관련문서 목록과 같은 방식이다).
     */
    cellCards(p, k) { return this.byState(p.cards)[k]; },
    /** 이 칸을 접어서 보여 줄 것인가 — 접기 대상이고 아직 안 폈을 때. */
    peeking(p) { return !this.findOpens(p) && this.foldable(p) && !this.subOpen[p.key]; },
    /** 세로축 모드의 상태 밴드 접기 — 지금 안 보는 상태를 통째로 치우고 화면을 벌 수 있게. */
    bandOpen(k) { return this.findActive?.category === k || !this.bandClosed[k]; },
    updateBoardAxis() {
      const width = this.$refs.board?.getBoundingClientRect().width || window.innerWidth;
      this.axis = width <= 900 ? "v" : "h";
      this.updateOptionsLayout();
    },
    toggleOptions() {
      this.optionsClosed = !this.optionsClosed;
      this.projOpen = false;
      this.savePrefs();
      this.$nextTick(() => this.updateBoardAxis());
    },
    toggleBand(k) {
      this.bandClosed = Object.assign({}, this.bandClosed, { [k]: !this.bandClosed[k] });
      this.savePrefs();
    },
    bandCount(k) {
      return this.allCards.filter((c) => c.statusCategory === k && (this.subView === "all" || c.mine)).length;
    },
    /** 하위 보기 모드 — 그룹별 설정이 있으면 그것, 없으면 상단 옵션이 정한 기본값. */
    /** 펼치기 버튼 — 접기 → 내 것만 → 전체 → 접기 로 순환한다. */
    epicTitle(k) { return k ? ((this.epicMap[k] || {}).title || k) : null; },
    epicPending(k) {
      if (!k) return false;
      const epic = this.epicMap[k];
      return !epic || !!epic.pending;
    },
    epicDisplayTitle(k) { return this.epicPending(k) ? "Epic 이름 확인 중" : this.epicTitle(k); },
    // VoC 티켓 제목 접두 [대분류 - 소분류] → 뱃지 세그먼트 / 제목에서 접두 제거(voc.js).
    vocSegs(title) { return vocBadgeSegs(title); },
    vocStrip(title) { return vocStripTitle(title); },
    /** 카드 좌측 띠 색 — 소속 Epic 의 시그니처 컬러. 없으면 null(중립). */
    sigOf(c) { return epicSig(c); },
    sigStyle(c) {
      // 그룹(부모 Task)은 epicKey 가 아니라 epic 필드를 쓴다 — 둘 다 받아 준다.
      const v = epicSig({ epicKey: c.epicKey || c.epic, voc: c.voc });
      return v ? { "--sig": v } : {};
    },
    // 급함 판정은 2줄 카드와 **같은 함수**를 쓴다. 그룹·Sub-Task 카드가 다른 기준으로 붉어지면
    // 같은 화면에서 '급함' 의 뜻이 두 개가 된다.
    isUrgentC(c) { return c.statusCategory !== "done" && isUrgent(c); },

    // ── 카드 드래그로 상태변경 ──────────────────────────────────────
    // 카드를 잡아 끌면 화면에 **오버레이 드랍가이드**가 뜬다: 가로축(칸반)에선 세로 3등분,
    // 세로축에선 가로 3등분. 영역 밖(가장자리 여백·영역 사이 틈)에 놓으면 **취소**다.
    // 클릭(티켓 열기)과의 충돌은 이동 임계값(8px)으로 가른다 — 그 미만이면 클릭으로 흘려보낸다.
    _bindDrag() {
      const root = this.$el;
      if (!root || this._dragBound) return;
      this._dragBound = true;
      let cand = null;   // pointerdown 후보 {key,title,cat,x0,y0,el}
      const findCard = (t) => t.closest && t.closest(".mt-card[data-key]");
      const onDown = (e) => {
        if (e.button !== 0 || this.drag) return;
        if (e.target.closest("button, a, input, select, textarea")) return;
        const el = findCard(e.target);
        if (!el) return;
        const key = el.getAttribute("data-key");
        // 일반 카드는 allCards, 그룹 부모 카드는 panels[].group 에 산다 — 둘 다 찾아야
        // '같은 상태에 놓기 = 취소' 판정(cat)이 그룹 카드에서도 동작한다.
        const c = this.allCards.find((x) => x.key === key)
          || (this.panels.find((p) => p.key === key) || {}).group;
        cand = { key, title: (c && (c.title || c.summary)) || key,
                 cat: (c && c.statusCategory) || null, x0: e.clientX, y0: e.clientY };
        this._dragEl = el;   // 원본 카드 — 드래그 중 흐리게(무엇이 들려 있는지 즉시 보이게)
      };
      const onMove = (e) => {
        if (!cand && !this.drag) return;
        if (!this.drag) {
          if (Math.hypot(e.clientX - cand.x0, e.clientY - cand.y0) < 8) return;   // 아직 클릭 범위
          this.drag = { ...cand, x: e.clientX, y: e.clientY, zone: null,
                        cols: this.axis === "h" ? this._measureCols() : null };
          document.body.classList.add("mtdnd-lock");
          this._dragEl && this._dragEl.classList.add("mtdnd-src");
        }
        this.drag.x = e.clientX; this.drag.y = e.clientY;
        const z = document.elementFromPoint(e.clientX, e.clientY);
        const zel = z && z.closest && z.closest(".mtdnd-z");
        this.drag.zone = (zel && !zel.classList.contains("cur")) ? zel.getAttribute("data-zone") : null;
      };
      const onUp = () => {
        if (this.drag) {
          const { key, zone, cat } = this.drag;
          this._endDrag();
          if (zone && zone !== cat) this._dropTo(key, zone);
          // 드래그였다면 이어지는 click(티켓 다이얼로그 열기)을 한 번 먹는다.
          const eat = (ev) => { ev.stopPropagation(); ev.preventDefault(); };
          document.addEventListener("click", eat, { capture: true, once: true });
          setTimeout(() => document.removeEventListener("click", eat, { capture: true }), 0);
        }
        cand = null;
      };
      const onKey = (e) => {
        if (e.key !== "Escape") return;
        if (this.drag) { this._endDrag(); cand = null; return; }
        // 드랍으로 연 전이 다이얼로그의 ESC — TicketDialog 의 체인과 같은 규칙:
        // 에디터에 포커스가 있으면 먼저 에디터에서 빠져나가고, 한 번 더 누르면 닫는다.
        if (!this.dragTrx) return;
        const ae = document.activeElement;
        if (ae && ae.closest && ae.closest('.ProseMirror, .tiptap, [contenteditable="true"]')) {
          e.preventDefault();
          try { ae.blur(); } catch (_) { /* noop */ }
          return;
        }
        this.dragTrx = null;
      };
      root.addEventListener("pointerdown", onDown);
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("keydown", onKey);
      this._unbindDrag = () => {
        root.removeEventListener("pointerdown", onDown);
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("keydown", onKey);
        this._dragBound = false;
      };
    },
    _endDrag() {
      this.drag = null;
      document.body.classList.remove("mtdnd-lock");
      this._dragEl && this._dragEl.classList.remove("mtdnd-src");
      this._dragEl = null;
    },
    /** 가로축 드랍존의 left/right 를 **실제 상태 칼럼**(.mt-colbg 자식)과 일치시키기 위한 측정.
     *  접힌 칼럼(34px)이 있으면 '모두 펼친' 기하(균등 3등분 + gap)로 재구성한다 — 접힘과 무관하게
     *  드랍존은 항상 같은 자리(사용자 요청: 폴딩 안 된 상태의 left/right 기준). 실패 시 null(폴백 flex). */
    _measureCols() {
      const bg = this.$el && this.$el.querySelector(".mt-colbg");
      if (!bg) return null;
      const kids = Array.from(bg.children);
      if (kids.length !== this.states.length) return null;
      const allOpen = this.states.every((st) => this.bandOpen(st.k));
      if (allOpen) {
        return kids.map((el) => { const r = el.getBoundingClientRect(); return { left: r.left, width: r.width }; });
      }
      const cr = bg.getBoundingClientRect();
      const cs = getComputedStyle(bg);
      const gap = parseFloat(cs.columnGap || cs.gap) || 0;
      const w = (cr.width - gap * (kids.length - 1)) / kids.length;
      return kids.map((_, i) => ({ left: cr.left + i * (w + gap), width: w }));
    },
    zoneStyle(i) {
      const c = this.drag && this.drag.cols && this.drag.cols[i];
      if (!c) return {};
      return { position: "absolute", left: c.left + "px", width: c.width + "px", top: "0", bottom: "0" };
    },
    /** 드랍 → 그 상태로 가는 전이를 찾아 실행. 필수 입력이 있으면 전이 다이얼로그로 넘긴다. */
    async _dropTo(key, zone) {
      this.actionError = null; this.actionMessage = ""; this.actionContext = key + " 상태 변경"; this.actionOperation = "read";
      // 완료로 보내는데 미완료 하위가 남아 있으면 먼저 확인(도네가드)
      if (zone === "done" && !(await confirmDoneDespiteOpenSubs(key))) return;
      let trs = [];
      try { trs = await api.transitions(key) || []; } catch (e) { this.actionError = e; return; }
      const t = trs.find((x) => x.toCategory === zone);   // done 은 Resolved 우선(서버 정렬)
      if (!t) {
        this.actionMessage = key + " — 현재 상태에서 그 상태로 가는 전이가 없습니다.";
        return;
      }
      const fld = t.fields || {};
      if (t.toCategory === "done" || (fld.fields || []).length || (fld.unsupported || []).length) {
        this.dragTrx = { ticket: key, transition: t };   // 필수 입력 → 다이얼로그
        return;
      }
      try {
        this.actionOperation = "write";
        const r = await api.doTransition(key, {
          id: t.id, targetStatusId: t.toId || "", targetStatusName: t.to || "",
          targetStatusCategory: t.toCategory || "",
        });
        if (r && r.ok === false) throw Object.assign(new Error(r.error || "전이에 실패했습니다."), r);
        pushToast({ kind: "success", title: key + " → " + (t.to || "전이"), timeout: 3500 });
        window.dispatchEvent(new CustomEvent("ticket-changed", { detail: {
          key, view: { key, statusCategory: zone },
        } }));
        if (r && r.cascade) window.dispatchEvent(new CustomEvent("cascade-prompt", { detail: r.cascade }));
      } catch (e) {
        this.actionError = e;
      }
    },
    onDragTrxDone() {
      const trx = this.dragTrx;
      const k = trx && trx.ticket;
      const statusCategory = trx && trx.transition && trx.transition.toCategory;
      this.dragTrx = null;
      if (k) window.dispatchEvent(new CustomEvent("ticket-changed", { detail: {
        key: k, view: { key: k, statusCategory },
      } }));
    },
  },
  template: `
  <div class="mytasks" :class="['ax-' + axis, { 'options-closed': optionsClosed,
       'mt-finding': findOpen, 'mt-find-active': findSpotlight }]"
       :style="{ '--mt-cols': gridCols, '--mt-options-width': optionsRenderedWidth + 'px' }">
    <!-- 상단 요약 타일. 조회 조건은 좌측 보기 옵션에 모은다. -->
    <div class="mt-top">
      <AdvancedSearchDialog v-if="advOpen" :projects="(me && me.searchProjects) || []" :my-id="myId"
                            :initial="jqlText" @apply="onAdvApply" @close="advOpen = false" />
      <div v-if="model && model.counts" class="mt-tiles">
        <div class="mt-tile over" :class="{ zero: !summaryCounts.overdue }">
          <b>{{ summaryCounts.overdue }}</b><span>지남</span></div>
        <div class="mt-tile today" :class="{ zero: !summaryCounts.today }">
          <b>{{ summaryCounts.today }}</b><span>오늘</span></div>
        <div class="mt-tile week" :class="{ zero: !summaryCounts.week }">
          <b>{{ summaryCounts.week }}</b><span>이번 주</span></div>
        <div class="mt-tile"><b>{{ summaryCounts.total }}</b><span>전체</span></div>
        <div class="mt-tile done"><b>{{ summaryCounts.done }}</b><span>최근 완료</span></div>
      </div>
    </div>

    <RequestNotice :error="err || streamError" service="jira" context="내 Task" :retry="() => load({ quiet: true })"
                   :busy="streamActive || retryPending" :cached="!!model" />
    <RequestNotice :error="actionError" service="jira" :context="actionContext" :operation="actionOperation" />
    <p v-if="actionMessage" class="mt-err" role="alert">{{ actionMessage }}</p>

    <div class="mt-workspace" :class="{ 'options-closed': optionsClosed }">
    ${OPTIONS_PANEL_TEMPLATE}
    <div class="mt-board" ref="board" :class="{ 'all-closed': states.every(st => !bandOpen(st.k)) }">
    <div class="mt-board-tools">
    ${BOARD_HEADER_TEMPLATE}
    </div>
    <div class="mt-board-lanes">
    <div v-if="axis === 'h'" class="mt-colbg" aria-hidden="true">
      <div v-for="st in states" :key="st.k" :class="'c-' + st.k"></div>
    </div>
    <section v-for="section in sections" :key="section.key" v-show="sectionPageVisible(section)"
             class="mt-task-section" :class="{ titled: section.title }" :data-task-section="section.key"
             :style="{ '--section-color': section.color || 'var(--muted)' }">
      <header v-if="section.title" class="mt-section-header">
        <span class="mt-section-mark" aria-hidden="true"></span>
        <h2>{{ section.title }}</h2><span v-if="section.label" class="mt-section-label">{{ section.label }}</span>
        <span class="mt-section-rule" aria-hidden="true"></span>
        <span class="mt-section-count">{{ sectionCount(section) }}개</span>
        <small v-for="extra in section.extra" :key="extra.epic" class="mt-section-extra">
          {{ extra.epic }} 다른 소속: {{ extra.names.join(' / ') }}
        </small>
      </header>
      ${TASK_SECTION_TEMPLATE}
    </section>
    <div class="mt-axis-more-row" :class="{ vertical: axis === 'v' }">
      <div v-for="st in states" :key="'more-' + st.k" class="mt-axis-more-cell"
           :class="['c-' + st.k, { closed: !bandOpen(st.k) }]">
        <button v-if="bandOpen(st.k) && axisHidden(st.k)" type="button" class="mt-axis-more-btn"
                @click="moreBand(st.k)">
          <span>{{ st.label }} · {{ axisHidden(st.k) }}개 더 보기</span>
          <small>{{ axisShown(st.k) }} / {{ axisEntryCount(st.k) }}</small>
        </button>
      </div>
    </div>
    </div>
    </div>
    </div>

    <TaskFindBar v-if="findOpen" ref="taskFind" :query="findQuery" :index="findIndex"
                 :total="findResults.length" :loading="findLoading"
                 @query="findQuery = $event" @next="nextFind" @close="closeFind" />

    <!-- ══ 카드 드래그 상태변경 — 오버레이 드랍가이드 ══
         가로축(칸반)이면 세로 3등분(위/중간/아래), 세로축이면 가로 3등분(좌/중/우).
         영역 밖 여백·틈에 놓으면 취소. 현재 상태 영역은 흐리게(놓아도 취소). -->
    <div v-if="drag" class="mtdnd-ov" :class="'ax-' + axis" aria-hidden="true">
      <div class="mtdnd-zones" :class="{ measured: !!drag.cols }">
        <div v-for="(st, i) in states" :key="'dz-' + st.k" class="mtdnd-z" :style="zoneStyle(i)"
             :class="['c-' + st.k, { hot: drag.zone === st.k, cur: drag.cat === st.k }]" :data-zone="st.k">
          <span class="mtdnd-zl"><em>To</em> {{ st.drop }}</span>
          <span v-if="drag.cat === st.k" class="mtdnd-zc">현재 상태</span>
        </div>
      </div>
      <div class="mtdnd-hint">영역 밖에 놓으면 취소 · ESC 취소</div>
      <div class="mtdnd-ghost" :style="{ left: drag.x + 'px', top: drag.y + 'px' }">{{ drag.key }} · {{ drag.title }}</div>
    </div>
    <!-- 드랍한 전이에 필수 입력(해결책 등)이 있으면 기존 전이 다이얼로그로 채운다 -->
    <TransitionDialog v-if="dragTrx" :ticket="dragTrx.ticket" :transition="dragTrx.transition"
                      @close="dragTrx = null" @done="onDragTrxDone()" />
  </div>`,
};
