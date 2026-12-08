// BulkCreateDialog.js — JSON 으로 여러 티켓을 한 번에 만든다.
//
// 2단계: [입력] → [미리보기 = 결과]
//   입력   : JSON 붙여넣기 + 예제/필드설명 + LLM 프롬프트 복사. 1차(스키마)+2차(서버 실값) 검증을
//            통과해야 다음으로 넘어간다. 오류는 **항목 인덱스·필드·사유**로 접히는 목록.
//   미리보기: 무엇이 만들어질지 **상위(Epic/부모 Task)별로 묶어** 보여 준다 — Task 화면의
//            'Task with SubTask' 와 같은 모양(머리=실제 상위 티켓, 안=새로 만들 티켓).
//
// ★ **결과 화면을 따로 두지 않는다.** 예전엔 만들고 나면 성공/실패 목록이 있는 다른 화면으로
//   넘어갔는데, 방금 본 카드와 그 목록을 눈으로 다시 짝지어야 했다. 지금은 **그 카드가 그대로
//   초록/붉게 바뀐다** — 어느 것이 됐고 어느 것이 안 됐는지 자리로 안다.
//   만드는 동안에는 진척 오버레이가 덮되 아래가 비쳐, 카드가 하나씩 초록이 되는 게 보인다.
//   명확한 실패는 JSON으로 고칠 수 있다. 응답 유실은 실패와 구분하고 기존 receipt로 확인한다.
//
// 규칙·예제·프롬프트는 lib/bulkSchema.js 단일 소스. 서버 검증기는 app/domain/bulk.py.
import { api } from "../../lib/api.js";
import DialogNoticeScope from './DialogNoticeScope.js';
import RequestNotice from './RequestNotice.js';
import { copyText } from "../../lib/ticketlink.js";
import { pushToast } from "../../lib/toast.js";
import { fromBackdrop } from "../../lib/backdrop.js";
import { validateBulk, exampleJson, fieldDocs, buildLlmPrompt } from "../../lib/bulkSchema.js";
import { categoryColor } from "../../lib/colors.js";
import { errorLines } from "../../lib/jsonlines.js";
import { formDraft } from "../../lib/formDraft.js";
import { resolveDraftKey, localDraftContext } from "../../lib/draftIdentity.js";
import { confirmBox } from "../../lib/confirm.js";
import { newMutationId } from "../../lib/mutationId.js";
import { newBulkRun, executeBulkRun, bulkRunResult, bulkScopeKey } from "../../lib/bulkCreateRun.js";
import TypeBadge from "./TypeBadge.js";
import JsonEditor from "./JsonEditor.js";
import PriIcon from "./PriIcon.js";
import Avatar from "./Avatar.js";
import DueText from "./DueText.js";

// 우측 안내 패널 — 접힘·폭은 티켓 다이얼로그의 측면 패널과 같은 관습으로 기억한다.
const GUIDE_HIDE_KEY = "blk.guideHidden";
const GUIDE_W_KEY = "blk.guideW";
const GUIDE_W_DEF = 320, GUIDE_W_MIN = 240, GUIDE_W_MAX = 560;
const COPY_FAILURE = { kind:'error', title:'복사 실패', context:'클립보드 복사',
  publicMessage:'복사하지 못했습니다. 브라우저의 클립보드 권한을 확인해 주세요.' };

function loadFlag(k) { try { return localStorage.getItem(k) === "1"; } catch (e) { return false; } }
function loadW(k) {
  try {
    const v = parseInt(localStorage.getItem(k), 10);
    return v >= GUIDE_W_MIN && v <= GUIDE_W_MAX ? v : GUIDE_W_DEF;
  } catch (e) { return GUIDE_W_DEF; }
}

/** 오늘부터 며칠 남았나 — Task 화면의 D-day 와 같은 값이어야 한다(카드·머리 공용). */
function dayDiff(ymd) {
  if (!ymd) return null;
  const d = new Date(ymd + "T00:00:00");
  if (isNaN(d)) return null;
  const t = new Date(); t.setHours(0, 0, 0, 0);
  return Math.round((d - t) / 86400000);
}

export default {
  name: "BulkCreateDialog",
  mixins: [formDraft(function () { return "bulk-create:" + this.mode; },
    ["src", "step", "items", "createMutationId", "creationRun", "result", "status", "done"], "ded", async function(scope) {
      this.executionScope = localDraftContext();
      return resolveDraftKey(scope);
    }, function() {
      return !!this.creationRun?.chunks.some(chunk => chunk.attempted) && !bulkRunResult(this.creationRun).ok;
    })],
  components: { DialogNoticeScope, RequestNotice, JsonEditor, TypeBadge, PriIcon, Avatar, DueText },
  props: { mode: { type: String, required: true } },     // 'task' | 'subtask'
  emits: ["close", "done"],
  data() {
    return {
      step: "input",          // input | preview (결과도 preview 에서 보인다)
      src: "",
      errors: [], warnings: [], errOpen: true, requestError: null, requestOperation: 'read',
      checking: false, busy: false, draftRetrying: false, unboundCloseRequested: false, discardingRun: false,
      items: [],              // 검증 통과한 항목
      opts: { types: [], priorities: [], components: [] },   // 프롬프트에 박을 실제 선택지
      result: null, createMutationId: "", creationRun: null, executionScope: null,
      // 진행 상황 — 카드 색과 진척 오버레이가 이걸 본다.
      //   status: 항목 index → { ok:true, key } | { ok:false, error }
      //   done  : 지금까지 처리한 건수(총 items.length 분의)
      status: {}, done: 0,
      // 미리보기에서 실제로 불러온 상위 티켓(Epic/부모 Task). key → badge | null(=없는 티켓).
      // 뱃지를 채우려고 받는 김에 **존재 여부 검수**까지 된다.
      refs: {}, refLoading: false,
      epicNames: {},          // 상위 티켓이 속한 Epic 의 이름(키만으론 뱃지에 적을 수 없다)
      // 우측 안내 — 티켓 다이얼로그의 측면 패널과 같은 관습(접기·폭 조절, 다음에도 그대로).
      guideHidden: loadFlag(GUIDE_HIDE_KEY), guideW: loadW(GUIDE_W_KEY),
    };
  },
  computed: {
    isSub() { return this.mode === "subtask"; },
    title() { return this.isSub ? "Bulk Sub Task 추가하기" : "Bulk Task 추가하기"; },
    canDiscardRun() { return !!this.creationRun && !!(this.result?.pending.length || this.result?.blocked); },
    docs() { return fieldDocs(this.mode); },
    /** 오류가 가리키는 **원문의 줄** — 편집기가 그 줄을 붉게 칠한다.
     *  "3번 항목의 duedate" 는 정확하지만 어디를 고칠지는 안 알려 준다. 줄로 바꿔 준다. */
    badLines() { return errorLines(this.src, this.errors); },
    /** 필드별 **실제 선택지** — 프롬프트에 박는 것과 같은 목록(둘이 갈라지면 안 된다).
     *  "P2-Major 같은 것" 이라고만 적어 두면 무엇이 되는지 몰라 한 번은 틀린다. */
    valueMap() {
      return {
        // type 에는 따로 덧붙이지 않는다 — 목록이 곧 설명이다. (Epic 밑에 만들 때 그 Epic 이
        // 다른 타입만 허용하면 서버 검증이 가능한 값을 짚어 준다 — 여기서 미리 겁줄 일이 아니다.)
        type: { list: this.opts.types, note: "" },
        priority: { list: this.opts.priorities, note: "" },
        components: { list: this.opts.components, note: "목록에 없는 값도 쓸 수 있습니다(경고만)" },
      };
    },
    /** 지금까지의 성공/실패 수 — 오버레이와 요약 줄이 같은 값을 쓴다. */
    tally() {
      let ok = 0, ng = 0, pending = 0;
      for (const state of Object.values(this.status))
        state.ok === true ? ok++ : state.ok === false ? ng++ : pending++;
      return { ok, ng, pending };
    },
    pct() { return this.items.length ? Math.round(this.done / this.items.length * 100) : 0; },
    /** 이 JSON 이 참조하는 상위 티켓 키들(Epic 또는 부모 Task) — 중복 제거. */
    refKeys() {
      const s = new Set();
      for (const it of this.items) {
        const k = this.isSub ? it.parent : it.epic;
        if (k) s.add(k);
      }
      return [...s];
    },
    /**
     * 새로 만들 티켓 하나하나의 재료 — Task 화면에서 **부모 밑 하위 카드**가 쓰는 것과 같은
     * 필드다(우선순위·번호·제목·담당자·기한). 미리보기 전용 필드를 지어내지 않는다:
     * "만들면 이렇게 보인다" 를 보여 주는 화면이 실제와 달라지면 미리보기가 아니다.
     * 묶기는 previewGroups 가 한다.
     */
    cards() {
      return this.items.map((it, i) => {
        const refKey = (this.isSub ? it.parent : it.epic) || null;
        const ref = refKey ? this.refs[refKey] : null;
        const pri = it.priority || "";
        const rank = pri ? this.opts.priorities.indexOf(pri) : -1;
        const dueDays = dayDiff(it.duedate);
        const voc = !this.isSub && !it.epic && /^\s*\[/.test(it.summary || "");
        const card = {
          key: "신규",                              // 아직 Jira 에 없다 — 번호 자리에 그렇게 적는다
          type: it.type,
          title: it.summary || "",
          pri, priRank: rank >= 0 ? rank : undefined,
          assignee: it.assignee || "", assigneeId: it.assignee || "",
          mine: false, statusCategory: "new",
          due: it.duedate || null, dueDays, resolved: null,
          // 상위 묶음 안에 들어가는 카드는 소속을 또 달지 않는다 — 머리에 이미 적혀 있다.
          epicKey: null,
          voc,
          isSub: false,
          parent: null,
          _i: i, _ref: refKey,
          // 만든 뒤에는 이 카드가 곧 결과다 — 성공하면 번호 자리에 **진짜 키**가 들어간다.
          _st: this.status[i] || null,
        };
        if (card._st && card._st.ok && card._st.key) card.key = card._st.key;
        const sig = refKey ? categoryColor(refKey) : (card.voc ? "var(--ty-story)" : null);
        card._sig = sig ? { "--sig": sig } : {};
        return card;
      });
    },
    /**
     * 미리보기 묶음 — 상위(Epic 또는 부모 Task)가 있으면 **Task 화면의 'Task with SubTask'**
     * 처럼 그 상위를 머리로 세우고 그 안에 새로 만들 티켓을 하위 카드로 넣는다.
     * 어떤 티켓 밑에 무엇이 생기는지는 위치로 보는 게 가장 빠르다 — 카드마다 소속 뱃지를
     * 반복해 다는 것보다 낫다. 상위가 없는 것들(Epic 없는 Task)은 머리 없이 한 묶음으로 모은다.
     */
    previewGroups() {
      const by = new Map(), loose = [];
      for (const c of this.cards) {
        if (!c._ref) { loose.push(c); continue; }
        if (!by.has(c._ref)) by.set(c._ref, { key: c._ref, cards: [] });
        by.get(c._ref).cards.push(c);
      }
      const out = [...by.values()].map((g) => {
        const t0 = this.refs[g.key] || null;
        // 머리는 **실제 티켓**이다 — Task 화면의 부모 카드와 같은 재료를 그대로 넘긴다.
        const head = t0 && {
          key: g.key, title: t0.summary || "", type: t0.type,
          pri: t0.priority || "", priRank: t0.priRank,
          assignee: t0.assignee || "", assigneeId: t0.assigneeId || "",
          statusCategory: t0.statusCategory, due: t0.due || null, resolved: t0.resolved || null,
          dueDays: dayDiff(t0.due), mine: false,
          epicKey: t0.epicKey || null,
          epicTitle: t0.epicKey ? (this.epicNames[t0.epicKey] || t0.epicKey) : "",
        };
        return {
          key: g.key, cards: g.cards, head,
          missing: this.refs[g.key] === null,          // 불러왔는데 없더라 — 생성 시 실패한다
          sig: categoryColor(g.key),
        };
      });
      if (loose.length) out.push({ key: "__none__", cards: loose, head: null, missing: false, sig: null });
      return out;
    },
  },
  mounted() {
    this._formReady.then(() => this.restoreBulkView()).catch(() => {});
    // 프롬프트에 박을 실제 선택지 — 실패해도 프롬프트는 만들 수 있다(그 자리에 안내가 들어간다).
    const tp = this.isSub ? Promise.resolve(["Sub-Task"]) : api.taskTypes().catch(() => []);
    Promise.all([tp, api.options("priorities").catch(() => []), api.options("components").catch(() => [])])
      .then(([types, pri, comp]) => {
        this.opts = {
          types: types || [],
          priorities: (pri || []).map((p) => p.name || p),
          components: (comp || []).map((c) => c.name || c),
        };
      });
    // Esc 는 이 창만 닫는다(뒤의 다이얼로그까지 닫히면 쓰던 JSON 이 날아간다).
    document.addEventListener("keydown", this._onKey = (e) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      if (!this.busy) this.preserveAndClose();
    }, true);
  },
  unmounted() { document.removeEventListener("keydown", this._onKey, true); },
  methods: {
    restoreBulkView() {
      if (this._formDead) return;
      this.unboundCloseRequested = false;
      if (!this.src) this.src = exampleJson(this.mode);
      if (this.creationRun) {
        this.items = this.creationRun.items;
        this.showRunResult(bulkRunResult(this.creationRun));
        this.step = "preview"; this.loadRefs();
      }
    },
    async retryDraftInitialization() {
      if (this.draftRetrying || this.formDraftReady || !this.formDraftError) return;
      this.draftRetrying = true;
      this._formReady = this.restoreFormDraft();
      try { await this._formReady; this.restoreBulkView(); }
      catch (_) { /* Show the retryable initialization error; keep the typed JSON visible. */ }
      finally { this.draftRetrying = false; }
    },
    async preserveAndClose() {
      if (this.busy || this.discardingRun) return;
      if (!this.formDraftReady && !this.creationRun && !this.createMutationId) {
        // No write exists, and an unknown actor must not acquire a durable user-scoped draft.
        if (this.src.trim()) { this.unboundCloseRequested = true; return; }
        this._formFinished = true; this._formDead = true; this.$emit("close"); return;
      }
      try { await this.flushFormDraft(); this.$emit("close"); }
      catch (_) { /* A receipt-bearing draft must be saved before closing. */ }
    },
    discardUnboundAndClose() {
      if (this.busy || this.formDraftReady || this.creationRun || this.createMutationId) return;
      this._formFinished = true; this._formDead = true; this.$emit("close");
    },
    async copySource() {
      const ok = await copyText(this.src);
      pushToast(ok ? { kind:'success', title:'입력 JSON을 복사했습니다' } : COPY_FAILURE);
    },
    async discardExecutionRecord() {
      if (this.busy || this.discardingRun || !this.creationRun) return;
      const result = bulkRunResult(this.creationRun);
      if (!result.pending.length && !result.blocked) return;
      this.discardingRun = true;
      try {
        if (!await confirmBox("이 실행 기록을 삭제할까요? 실제 생성된 Jira 티켓은 삭제되지 않습니다. 결과 미확정 항목은 Jira에서 생성 여부를 확인한 뒤 새로 작성해야 중복 생성을 피할 수 있습니다.",
          { okLabel: "실행 기록 삭제", danger: true, note: "필요한 입력은 먼저 JSON으로 복사하세요. 기록 삭제 후에는 이 요청의 결과를 LTM에서 다시 확인할 수 없습니다." })) return;
        await this.finishFormDraft();
        this.$emit("close");
      } catch (_) { this._formFinished = false; /* Failed local deletion keeps the record visible. */ }
      finally { this.discardingRun = false; }
    },
    setGuideHidden(v) {
      this.guideHidden = v;
      try { localStorage.setItem(GUIDE_HIDE_KEY, v ? "1" : "0"); } catch (e) { /* noop */ }
    },
    /** 왼쪽 가장자리를 끌어 폭 조절 — 오른쪽 패널이라 왼쪽으로 끌면 넓어진다. */
    startGuideDrag(e) {
      const x0 = e.clientX, w0 = this.guideW;
      const onMove = (ev) => {
        this.guideW = Math.max(GUIDE_W_MIN, Math.min(GUIDE_W_MAX, w0 - (ev.clientX - x0)));
      };
      const onUp = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
        document.body.style.userSelect = "";
        try { localStorage.setItem(GUIDE_W_KEY, String(this.guideW)); } catch (e) { /* noop */ }
      };
      document.body.style.userSelect = "none";     // 드래그 중 글자 선택 방지
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    },
    /** 오류가 가리키는 줄로 편집기를 스크롤한다(미리보기/결과 단계에선 편집기가 없다). */
    goToError(e) {
      const ln = errorLines(this.src, [e])[0];
      if (ln && this.$refs.ed) this.$refs.ed.revealLine(ln);
    },

    /** 이 필드에 고를 수 있는 값이 있나(표의 설명 칸이 그때만 목록을 편다). */
    valuesFor(f) { return this.valueMap[f] || null; },
    /** 값을 눌러 복사 — 목록을 보고 손으로 옮겨 적다 오타를 내는 게 흔하다. */
    async copyVal(v) {
      const ok = await copyText(v);
      pushToast(ok ? { kind: "success", title: `'${v}' 복사됨`, timeout: 2500, key: "blk-val" }
                   : { ...COPY_FAILURE, key: "blk-val" });
    },

    async copyPrompt() {
      const ok = await copyText(buildLlmPrompt(this.mode, this.opts));
      pushToast(ok
        ? { kind: "success", icon: "📋", title: "LLM 프롬프트를 복사했습니다",
            message: "쓰던 LLM 에 붙여넣고 만들 티켓을 설명하세요.", timeout: 5000 }
        : COPY_FAILURE);
    },

    /** 1차(스키마) → 2차(서버 실값). 둘 다 통과해야 미리보기로 넘어간다. */
    async check() {
      if (this.checking) return;
      this.errors = []; this.warnings = []; this.requestError = null; this.requestOperation = 'read';
      const r = validateBulk(this.src, this.mode);
      if (!r.ok) { this.errors = r.errors; this.warnings = r.warnings; this.errOpen = true; return; }
      this.warnings = r.warnings;
      this.checking = true;
      try {
        const sv = await api.bulkValidate({ mode: this.mode, items: r.data.items });
        this.warnings = (this.warnings || []).concat(sv.warnings || []);
        if (!sv.ok) { this.errors = sv.errors || []; this.errOpen = true; return; }
        this.items = r.data.items;
        this.step = "preview";
        this.loadRefs();                 // 상위 티켓을 실제로 받아 뱃지를 채운다(= 존재 검수)
      } catch (e) {
        this.requestError = e;
        this.errOpen = true;
      } finally { this.checking = false; }
    },

    /**
     * 미리보기가 참조하는 상위 티켓을 실제로 받아 온다 — **Task 화면과 똑같이 그리려면**
     * 뱃지(요약)로는 부족하다(담당자·기한·우선순위·소속 Epic 이 다 필요하다). 그래서 티켓
     * 전체를 받고, 소속 Epic 의 **이름**은 한 번 더 조회한다(Epic 키만으론 못 적는다).
     * 못 받은 것은 null 로 남겨 '없는 티켓' 으로 드러낸다 — 만들기 전에 눈으로 걸러낸다.
     */
    async loadRefs() {
      const keys = this.refKeys.filter((k) => !(k in this.refs));
      if (!keys.length) return;
      this.refLoading = true;
      try {
        await Promise.all(keys.map((k) =>
          api.ticket(k)
            .then(async (t) => {
              if (t && t.epicKey && !(t.epicKey in this.epicNames)) {
                const b = await api.ticketBadge(t.epicKey).catch(() => null);
                this.epicNames = { ...this.epicNames, [t.epicKey]: (b && (b.epicName || b.summary)) || t.epicKey };
              }
              this.refs = { ...this.refs, [k]: t || null };
            })
            .catch(() => { this.refs = { ...this.refs, [k]: null }; })));
      } finally { this.refLoading = false; }
    },

    /**
     * 만들기 — **작은 묶음으로 나눠 보낸다.**
     *
     * 한 번에 다 보내면 서버가 다 끝낼 때까지 화면은 아무 말도 못 한다. 100건이면 몇 분이고,
     * 그동안 사용자는 멎은 건지 도는 건지 알 수 없다. 나눠 보내면 **진척이 진짜 값**이 되고,
     * 끝난 항목의 카드를 바로 초록/붉게 칠할 수 있다.
     * 1건씩 보내지 않는 이유: 서버의 상위 조회 메모이즈가 요청 단위라, 1건씩이면 같은 부모를
     * 건마다 다시 묻게 된다. 묶음 안에서는 한 번만 묻는다.
     */
    async create() {
      if (this.busy || this.discardingRun) return;
      this.busy = true;
      try {
        await this._formReady;
        if (this.creationRun && bulkRunResult(this.creationRun).blocked) {
          this.showRunResult(bulkRunResult(this.creationRun)); return;
        }
        await this.checkExecutionScope(this.creationRun?.scope || this.executionScope);
        if (!this.creationRun) {
          this.createMutationId = newMutationId("bulk-create");
          this.creationRun = newBulkRun(this.mode, this.items, this.createMutationId, this.executionScope);
        }
        this.items = this.creationRun.items;
        this.result = null;
        const result = await executeBulkRun(this.creationRun, async body => {
          await this.checkExecutionScope(this.creationRun.scope);
          const blocked = bulkRunResult(this.creationRun).blocked;
          if (blocked) throw new Error(blocked);
          return api.bulkCreate(body);
        },
          () => this.flushFormDraft(), partial => { this.status = partial.status;
            this.done = partial.created.length + partial.failed.length; });
        this.showRunResult(result);
        // ★ 건마다 ticket-changed 를 쏘면 안 된다 — 목록 뷰가 항목마다 '필터에서 제외' 토스트를
        //   띄워 10건이면 토스트가 10개 쌓인다(실제로 3건에 3개가 떴다). 갱신은 부모가 **한 번**
        //   force-refresh 로 한다(onBulkDone).
        this.$emit("done", this.result);
        if (result.ok) await this.finishFormDraft(true);
      } catch (error) {
        if (this.creationRun) this.showRunResult(bulkRunResult(this.creationRun));
        this.requestError = error; this.requestOperation = 'write';
      } finally { this.busy = false; }
    },
    showRunResult(result) {
      this.result = result; this.status = result.status;
      this.done = result.created.length + result.failed.length;
    },
    async checkExecutionScope(expected) {
      const current = await api.bulkCreateContext();
      if (expected && bulkScopeKey(current) !== bulkScopeKey(expected))
        throw new Error("작성 중 Jira 연결·프로젝트가 변경됐습니다. 원래 연결로 돌아온 뒤 같은 요청을 확인하세요.");
      if (!expected) this.executionScope = current;
    },

    /** 실패분만 다시 JSON 으로 — 고쳐서 다시 돌리라고. */
    async copyFailed() {
      const idx = new Set((this.result.failed || []).map((f) => f.index));
      const items = this.items.filter((_, i) => idx.has(i));
      const ok = await copyText(JSON.stringify({ mode: this.mode, items }, null, 2));
      pushToast(ok
        ? { kind: "success", icon: "📋", title: `실패한 ${items.length}건을 JSON 으로 복사했습니다`, timeout: 5000 }
        : COPY_FAILURE);
    },
    retryFailed() {
      this.showRunResult(bulkRunResult(this.creationRun));
      if (this.result.blocked || this.result.pending.length || this.result.notStarted.length) return;
      const idx = new Set((this.result.failed || []).map((f) => f.index));
      this.src = JSON.stringify({ mode: this.mode, items: this.items.filter((_, i) => idx.has(i)) }, null, 2);
      this.result = null; this.items = []; this.errors = []; this.step = "input";
      this.status = {}; this.done = 0;
      this.createMutationId = ""; this.creationRun = null;
    },
  },
  template: `
  <div class="blk-ov" @click.self="!busy && fromBackdrop($event) && preserveAndClose()">
    <div class="blk">
      <div class="blk-h">
        <b>{{ step === 'input' ? title : (result ? 'Bulk 생성 결과' : 'Bulk 생성 미리보기') }}</b>
        <span class="blk-h-s" v-if="step === 'input'">JSON 기반</span>
        <span class="blk-h-s" v-else>{{ items.length }}건</span>
        <button class="lp-x" :disabled="busy" @click="preserveAndClose" aria-label="닫기">✕</button>
      </div>
      <DialogNoticeScope inset>

      <!-- ── 1) 입력 ─────────────────────────────────────────────── -->
      <div v-if="step === 'input'" class="blk-body" :class="{ 'guide-hidden': guideHidden }"
           :style="{ '--guide-w': guideW + 'px' }">
        <!-- 편집기는 칸을 꽉 채운다(여백 없음) — JSON 은 줄이 길어 한 글자라도 더 보이는 쪽이 낫다.
             오류가 가리키는 줄은 붉게 표시된다(errorLines 가 항목 번호를 줄번호로 바꾼다). -->
        <JsonEditor ref="ed" v-model="src" :bad-lines="badLines"
                    placeholder="여기에 JSON 을 붙여넣으세요" />
        <!-- 접기 버튼·폭 손잡이는 **패널 밖(.blk-body 기준)** 에 둔다.
             패널 안에 두면 그 패널의 overflow:auto 가 경계 밖으로 나온 절반을 **잘라 버려**
             버튼이 반만 보였다(리포트된 증상). -->
        <button v-if="!guideHidden" class="blk-guide-hide" title="작성 안내 접기"
                @click="setGuideHidden(true)">›</button>
        <div v-if="!guideHidden" class="blk-guide-grip" title="너비 조절 — 드래그"
             @mousedown.prevent="startGuideDrag"></div>
        <!-- 접힌 상태의 손잡이 — 티켓 다이얼로그 측면 패널과 같은 관습(가장자리 기둥). -->
        <button v-if="guideHidden" class="blk-guide-show stub" title="작성 안내 펼치기"
                @click="setGuideHidden(false)">
          <span class="st-ic">‹</span>
          <span class="st-label">작성 안내</span>
          <span class="st-dots" aria-hidden="true"><i></i><i></i><i></i></span>
        </button>
        <aside v-if="!guideHidden" class="blk-side">
          <div class="blk-side-h">필드</div>
          <!-- 고를 수 있는 값은 **그 필드 줄 안에** 넣는다. 표 밑에 따로 두면 무엇이 어느 필드
               얘기인지 눈으로 다시 이어 붙여야 한다. 값은 눌러서 복사된다. -->
          <table class="blk-ftab">
            <thead><tr><th>필드</th><th>필수</th><th>설명 · 고를 수 있는 값</th></tr></thead>
            <tbody>
              <tr v-for="d in docs" :key="d.f" :class="{ req: d.req.indexOf('필수') === 0 }">
                <td><code>{{ d.f }}</code></td>
                <td class="bf-req">{{ d.req }}</td>
                <td class="bf-d">
                  {{ d.d }}
                  <template v-if="valuesFor(d.f)">
                    <div v-if="valuesFor(d.f).list.length" class="bv-body">
                      <button v-for="x in valuesFor(d.f).list" :key="x" class="bv-x"
                              :title="'클릭하면 복사됩니다 — ' + x" @click="copyVal(x)">{{ x }}</button>
                    </div>
                    <div v-else class="bv-none">값 목록을 불러오는 중…</div>
                    <div v-if="valuesFor(d.f).note" class="bv-note">{{ valuesFor(d.f).note }}</div>
                  </template>
                </td>
              </tr>
            </tbody>
          </table>

          <div class="blk-side-h">규칙</div>
          <ul class="blk-rules">
            <li v-if="isSub">상위 Task 는 <b>이미 존재</b>해야 합니다(이 JSON 안의 티켓 불가).</li>
            <li v-else>Epic 이 없으면 <code>"epic": null</code> 을 <b>명시</b>합니다.</li>
            <li>Task 와 Sub-Task 를 한 번에 섞을 수 없습니다.</li>
            <li>JSON 에 <code>//</code> 주석을 써도 됩니다(만들 때 자동으로 걷어냅니다).</li>
            <li>type · priority · components 는 <b>대소문자를 가리지 않습니다</b>.</li>
            <li>본문은 Markdown — 체크박스 <code>- [ ]</code>·표·불릿 지원.</li>
            <li>이미지·파일 첨부 불가. 링크는 <b>웹(http/https)</b>만.</li>
          </ul>
        </aside>
      </div>

      <!-- ── 2) 미리보기 — Task 화면의 'Task with SubTask' 처럼 상위 밑에 새 티켓을 넣어 보인다.
           상위(Epic/부모 Task)는 **실제로 불러와** 머리에 세운다(= 존재 검수도 된다). ────── -->
      <div v-else class="blk-prev">
        <!-- 만드는 중 — **진짜 진척**이다(묶음이 끝날 때마다 오른다). 화면을 덮되 아래가 비치게
             둔다: 어느 카드가 이미 초록으로 바뀌었는지 보이는 편이 기다리기 낫다. -->
        <div v-if="busy" class="blk-prog">
          <div class="bp-box">
            <div class="bp-t">티켓을 만드는 중… <b>{{ done }}</b> / {{ items.length }}</div>
            <div class="bp-bar"><i :style="{ width: pct + '%' }"></i></div>
            <div class="bp-sub">
              <span class="ok">성공 {{ tally.ok }}</span>
              <span v-if="tally.ng" class="ng">실패 {{ tally.ng }}</span>
              <span v-if="tally.pending" class="warn">결과 확인 중 {{ tally.pending }}</span>
              <span class="bp-note">Jira 는 되돌릴 수 없어 한 건씩 차례로 만듭니다.</span>
            </div>
          </div>
        </div>
        <!-- 다 만든 뒤 요약 — 별도 화면으로 넘기지 않는다. 방금 본 카드가 그대로 색으로 답한다. -->
        <div v-if="result" class="blk-done" :class="{ ng: result.failed.length }">
          <b>{{ result.created.length }}건</b> 만들었습니다<template v-if="result.failed.length">,
            <b class="ng">{{ result.failed.length }}건</b> 실패</template><template v-if="result.pending.length">,
            <b class="warn">{{ result.pending.length }}건</b> 결과 확인 필요</template><template v-if="result.notStarted.length">,
            {{ result.notStarted.length }}건 아직 요청하지 않음</template>.
          <span v-if="result.blocked" class="bd-hint" role="alert">{{ result.blocked }}</span>
          <span v-else-if="result.pending.length" class="bd-hint">응답이 없어도 생성됐을 수 있습니다. 같은 요청으로 확인합니다.</span>
          <span v-if="result.failed.length" class="bd-hint">붉은 카드가 실패한 항목입니다.</span>
        </div>
        <div v-if="refLoading" class="blk-refload">상위 티켓을 확인하는 중…</div>
        <div v-for="g in previewGroups" :key="g.key" class="blk-g"
             :class="{ 'mt-gcard2 k-task': g.key !== '__none__' }"
             :style="g.sig ? { '--sig': g.sig } : {}">
          <!-- 상위 머리 — **실제 티켓이므로 Task 화면의 부모 카드를 그대로 그린다**(우선순위·타입·
               번호·제목·소속 Epic·담당자·기한). 여기서 필드를 줄이면 '만들면 이렇게 보인다' 가
               거짓이 된다. 다만 눌러 여는 기능은 없다(tkt 를 달지 않는다 — 미리보기 창이다). -->
          <div v-if="g.key !== '__none__'" class="mt-gh">
            <div v-if="g.head" class="mt-card parent">
              <PriIcon :rank="g.head.priRank" :name="g.head.pri" />
              <TypeBadge :type="g.head.type" />
              <span class="mt-key">{{ g.head.key }}</span>
              <span class="mt-title">{{ g.head.title }}</span>
              <span v-if="g.head.epicKey" class="mt-epic" :title="'Epic: ' + g.head.epicTitle">{{ g.head.epicTitle }}</span>
              <span v-else class="mt-epic none">Epic 없음</span>
              <span class="mt-sep" aria-hidden="true"></span>
              <span class="mt-owner" :title="(g.head.assignee || '미할당') + ' 담당'">
                <Avatar :user="g.head.assigneeId" :name="g.head.assignee" :size="16" />{{ g.head.assignee || '미할당' }}</span>
              <DueText :card="g.head" />
              <span class="blk-gn">+{{ g.cards.length }}건 생성</span>
            </div>
            <div v-else class="mt-card parent miss">
              <span class="mt-key">{{ g.key }}</span>
              <span class="mt-title">{{ g.missing ? '없는 티켓입니다 — 이 항목들은 실패합니다' : '불러오는 중…' }}</span>
            </div>
          </div>
          <div v-else class="blk-none-h">{{ isSub ? '상위 없음' : 'Epic 없이 만드는 티켓' }} · {{ g.cards.length }}건</div>
          <!-- 새로 만들 티켓 — Task 화면에서 **부모 밑의 하위 카드와 같은 한 줄 배치**다
               (우선순위 · 번호 · 제목 · 담당자 · 기한). 소속은 머리에 이미 적혀 있어 다시 안 단다. -->
          <div class="mt-gbody one">
            <div v-for="c in g.cards" :key="c._i" class="mt-card"
                 :class="{ 'blk-ok': c._st && c._st.ok === true, 'blk-ng': c._st && c._st.ok === false,
                           'blk-pending': c._st && c._st.ok === null }"
                 :style="c._sig">
              <PriIcon :rank="c.priRank" :name="c.pri" />
              <!-- ★ Task 화면의 그룹 안 카드에는 타입 뱃지가 없다(거기선 전부 Sub-Task 라 자명하다).
                   여기서는 다르다 — **무엇을 만드는지가 이 화면의 요점**이고, task 모드에서는
                   Task·Bug·Story 가 섞인다. JSON 에 적은 type 이 맞게 읽혔는지 여기서 확인한다. -->
              <TypeBadge :type="c.type" />
              <span class="mt-key">{{ c.key }}</span>
              <span class="mt-title">{{ c.title }}</span>
              <span class="mt-owner" :title="(c.assignee || '미할당') + ' 담당'">
                <Avatar :user="c.assigneeId" :name="c.assignee" :size="15" />{{ c.assignee || '미할당' }}</span>
              <DueText :card="c" />
              <!-- 결과 표식 — 색만으로는 색각 차이를 못 넘는다. 글자로도 말한다. -->
              <span v-if="c._st" class="blk-mark" :class="c._st.ok === true ? 'ok' : c._st.ok === false ? 'ng' : 'warn'">
                {{ c._st.ok === true ? '생성됨' : c._st.ok === false ? '실패' : '확인 필요' }}</span>
              <details v-if="c._st && c._st.ok !== true" class="blk-result-details"><summary>처리 결과 상세</summary>
                <RequestNotice :error="{...c._st,message:c._st.error,uncertain:c._st.ok === null}" context="티켓 생성 결과" operation="write" />
              </details>
            </div>
          </div>
        </div>
      </div>

      <!-- 오류/경고 — 접히는 목록 -->
      <div v-if="formDraftError || unboundCloseRequested" class="blk-err" role="alert">
        <RequestNotice :error="formDraftFailure || formDraftError" service="app" context="초안 보존" />
        <template v-if="!formDraftReady">
          <span>연결 확인 전 입력은 이 창에만 보관됩니다. 닫기 전에 JSON을 복사할 수 있습니다.</span>
          <button class="cmt-ed-btn" :disabled="draftRetrying || !formDraftError" @click="retryDraftInitialization">{{ draftRetrying ? '확인 중…' : '연결 확인 다시 시도' }}</button>
          <button v-if="src.trim()" class="cmt-ed-btn" @click="copySource">입력 JSON 복사</button>
          <button v-if="unboundCloseRequested" class="cmt-ed-btn" @click="discardUnboundAndClose">입력 버리고 닫기</button>
        </template>
      </div>
      <RequestNotice :error="requestError" :operation="requestOperation" context="일괄 생성" :busy="checking || busy"
        :retry="requestOperation === 'read' ? check : null" />
      <div v-if="errors.length || warnings.length" class="blk-errs" :class="{ folded: !errOpen }">
        <button class="blk-errs-h" @click="errOpen = !errOpen">
          <span class="chev" :class="{ open: errOpen }">▸</span>
          <b v-if="errors.length" class="ng">오류 {{ errors.length }}</b>
          <b v-if="warnings.length" class="warn">경고 {{ warnings.length }}</b>
        </button>
        <div v-if="errOpen" class="blk-errs-b">
          <!-- 오류를 누르면 편집기가 그 줄로 간다 — 표시만 하고 찾아가게 두면 헛수고다. -->
          <div v-for="(e, i) in errors" :key="'e' + i" class="blk-err jump" @click="goToError(e)">
            <span class="blk-at" v-if="e.index !== null && e.index !== undefined">#{{ e.index + 1 }}</span>
            <code v-if="e.field">{{ e.field }}</code><span>{{ e.message }}</span>
          </div>
          <div v-for="(w, i) in warnings" :key="'w' + i" class="blk-err warn">
            <span class="blk-at" v-if="w.index !== null && w.index !== undefined">#{{ w.index + 1 }}</span>
            <code v-if="w.field">{{ w.field }}</code><span>{{ w.message }}</span>
          </div>
        </div>
      </div>

      <div class="blk-f">
        <template v-if="step === 'input'">
          <!-- 이 창에서 **가장 먼저 눌러야 하는** 버튼이다(JSON 을 손으로 쓰는 사람은 드물다).
               다른 보조 버튼과 같은 회색이면 그게 안 보인다 → 제 색을 준다. -->
          <button class="cmt-ed-btn blk-prompt" @click="copyPrompt">
            <span class="bp-ic">📋</span>JSON 생성 LLM 프롬프트 복사</button>
          <span class="blk-hint">JSON 을 만들 때 쓰세요</span>
          <button class="cmt-ed-btn primary" :disabled="checking || !formDraftReady" @click="check">
            {{ checking ? '확인 중…' : '다음 (미리보기)' }}</button>
        </template>
        <template v-else-if="!result">
          <button class="cmt-ed-btn ghost" :disabled="busy" @click="step = 'input'">뒤로가기</button>
          <span class="blk-hint">{{ busy ? done + ' / ' + items.length + ' 진행 중…'
                                         : items.length + '건을 차례로 만듭니다' }}</span>
          <button class="cmt-ed-btn primary" :disabled="busy" @click="create">
            {{ busy ? '만드는 중…' : '생성하기' }}</button>
        </template>
        <template v-else>
          <!-- 실패분 회수 — Jira 는 롤백이 없으니, 고쳐서 다시 돌리는 게 유일한 복구다. -->
          <button v-if="result.pending.length || result.notStarted.length" class="cmt-ed-btn primary" :disabled="busy || discardingRun || !!result.blocked" @click="create">같은 요청으로 결과 확인·계속</button>
          <button v-if="canDiscardRun" class="cmt-ed-btn ghost" :disabled="busy || discardingRun" @click="copySource">입력 JSON 복사</button>
          <button v-if="canDiscardRun" class="cmt-ed-btn ghost" :disabled="busy || discardingRun" @click="discardExecutionRecord">실행 기록 삭제</button>
          <button v-if="result.failed.length" class="cmt-ed-btn ghost" :disabled="busy || !!result.blocked || result.pending.length || result.notStarted.length" @click="copyFailed">실패분 JSON 복사</button>
          <button v-if="result.failed.length" class="cmt-ed-btn ghost" :disabled="busy || !!result.blocked || result.pending.length || result.notStarted.length" @click="retryFailed">실패분만 다시</button>
          <span class="blk-hint">{{ result.failed.length ? '실패한 것만 골라 고칠 수 있습니다' : '' }}</span>
          <button class="cmt-ed-btn primary" :disabled="busy" @click="preserveAndClose">닫기</button>
        </template>
      </div>
      </DialogNoticeScope>
    </div>
  </div>`,
  setup() { return { fromBackdrop }; },
};
