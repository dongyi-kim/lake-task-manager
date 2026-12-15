// CommentEditor.js — TipTap 기반 댓글 작성/수정 에디터 (모던 Confluence/Jira 스타일).
// · 마크다운 input rule: '# '·'## '·'- '·'1. '·'> '·백틱3개 실시간 변환 (StarterKit)
// · 고정 툴바: 굵게/기울임/취소선/코드 · H1~3 · 불릿/번호/인용/코드블록 · 링크/표/이미지
// · @사람 멘션: '@' 입력 → 유저 자동완성 팝업 → [~사번] 으로 저장(읽기 시 사용자 링크)
// · 링크 붙여넣기: URL 붙여넣으면 자동 링크(문서/웹 뱃지는 읽기 렌더에서 앱이 처리)
// · 이미지 붙여넣기/드롭 = 제출 시 업로드: 로컬 objectURL 미리보기 → 제출 때 첨부 업로드·롤백
// 부모는 submitFn(finalHTML) 만 넘긴다(작성/수정은 부모가 선택). 출력은 HTML(서버가 wiki 로 변환).
import { loadTiptap } from "../../lib/tiptap.js";
import { ensureHljsTheme } from "../../lib/hljs.js";
import { editorDraftMethods } from "../editor/editorDraft.js";
import { editorSubmissionMethods } from "../editor/editorSubmission.js";
import { api } from "../../lib/api.js";
import RequestNotice from './RequestNotice.js';
import { responseFailure, userFacingFailure } from "../../lib/requestFailure.js";
import LinkPicker from "./LinkPicker.js";
import MarkdownTableDialog from "./MarkdownTableDialog.js";
import ConfluenceMacroDialog from "./ConfluenceMacroDialog.js";
import { macroNodeType } from "../../lib/confluenceMacros.js";
import { editorOutline } from "../editor/editorOutline.js";
import { pushToast } from "../../lib/toast.js";
import { agentApi } from "../../lib/agentApi.js";
import { beginBusy } from "../../lib/uibusy.js";
import AgentSettingsDialog from "./AgentSettingsDialog.js";
import { liftSections, normalizeAiHtml } from "../editor/contentTransforms.js";
import { markdownEditorHtml } from "../editor/editorMarkdown.js";
import { DESCRIPTION_FORMATS, descriptionTemplateMethods } from "../editor/descriptionTemplates.js";
import {
  EDITOR_HEIGHT_KEY, EDITOR_HEIGHT_MIN, EDITOR_HEIGHT_MAX,
  loadEditorHeight, saveEditorHeight, validEditorHeight,
} from "../editor/editorHeight.js";
import { escapeHtml as esc, hasEditorContent } from "../editor/editorHtml.js";
import {
  UPLOAD_TRIES, sleep, stripPendingRef, fitWidth, fmtSize,
} from "../editor/editorFiles.js";
import {
  jiraBase, normalizeAppUrl, confTitleFromUrl, ticketLabel,
  openBadgeEditor, updateBadgeTitle,
} from "../editor/linkBadges.js";
import {
  createEditorExtensions, STYLES, FONTS, COLORS, BGCOLORS,
} from "../editor/editorExtensions.js";
import { fencedCodeNodes, hasClipboardCodeHtml, hasClipboardTableHtml, tsvTableNode } from "../editor/editorClipboard.js";
import COMMENT_EDITOR_TEMPLATE from "../editor/commentEditorTemplate.js";
import { newMutationId } from "../../lib/mutationId.js";

export { normalizeAiHtml } from "../editor/contentTransforms.js";

const URL_RE = /^https?:\/\/\S+$/i;

export default {
  name: "CommentEditor",
  components: { RequestNotice, LinkPicker, MarkdownTableDialog, AgentSettingsDialog, ConfluenceMacroDialog },
  props: {
    ticketKey: { type: String, required: true },
    initial: { type: String, default: "" },            // 수정 시 기존 HTML
    submitLabel: { type: String, default: "등록" },
    submitFn: { type: Function, required: true },       // async (html) => any (실패 시 throw)
    submitAdapter: { type: Function, default: null },
    readOnly: { type: Boolean, default: false },
    headingNumbering: { type: Boolean, default: false },
    autoNumberHeadings: { type: Boolean, default: false },
    // 이 에디터가 더 큰 화면의 **한 필드**로 들어갈 때(예: 상태 전이 화면)는 자기 버튼 줄을
    // 감춘다. 화면에 제출 버튼이 두 개면 무엇이 무엇을 하는지 알 수 없다.
    // 바깥에서 ref 로 submit() 을 부르면 이미지 업로드·초안 정리까지 그대로 탄다 —
    // 그 로직을 밖에서 다시 짜면 반드시 어긋난다.
    hideFooter: { type: Boolean, default: false },
    // A larger form may submit without a comment; standalone comments remain required.
    allowEmpty: { type: Boolean, default: false },
    // 영역 구분선(=== 제목 ===)을 쓸 수 있는가. **본문에서만 켠다.**
    // 티켓 뷰가 영역으로 쪼개 보여 주는 건 설명뿐이라, 댓글에서 구분선을 허용하면 편집기에선
    // 선으로 보이다가 등록하면 그냥 '=== 제목 ===' 글자로 남는다 — 없는 구조를 약속하는 셈이다.
    sections: { type: Boolean, default: false },
    // 자리표시자 문구 — 댓글이 아닌 곳(에이전트 채팅)에 임베드될 때 바꾼다. 빈 값 = 기본.
    placeholder: { type: String, default: "" },
    // 이 에디터가 무엇을 쓰는 중인가 — **초안 저장소를 가르는 열쇠**다.
    // 예전엔 "내용이 비었으면 새 댓글" 로 봤는데, 설명이 빈 티켓의 본문 편집기가 같은 조건에
    // 걸려 **새 댓글 초안을 본문에 불러왔다**. 목적이 다르면 칸도 달라야 한다.
    kind: { type: String, default: "comment" },   // comment | description | transition
    // 티켓 다이어로그가 이미 가진 담당/보고/최근 댓글 맥락. 네트워크 지연 중에도 이들이 먼저 뜬다.
    mentionUsers: { type: Array, default: () => [] },
    // 일반 새 댓글 외의 일회성 작성 화면도 같은 IndexedDB 초안/이미지 복원 경로를 쓸 수 있다.
    // 호출자가 목적까지 포함한 scope를 명시해야 하며, "new:TICKET" 댓글 초안과는 별도 키다.
    draftScope: { type: String, default: "" },
    mutationPending: { type: Boolean, default: false },
    // 설명 편집에서 크게 늘린 값이 새 댓글 작성창까지 화면을 채우지 않도록 자리별 저장 키와
    // 기본 높이를 받을 수 있다. 사용자가 조절한 높이는 각 자리에서 계속 기억한다.
    heightKey: { type: String, default: EDITOR_HEIGHT_KEY },
    initialHeight: { type: Number, default: 0 },
  },
  emits: ["submitted", "cancel", "outline"],
  watch: {
    readOnly(value) { if (this._ed && !this.busy) this._ed.setEditable(!value); },
    autoNumberHeadings() { if (this._ed) this._ed.view.dispatch(this._ed.state.tr.setMeta("headingNumbering", true)); },
  },
  data() { return { ready: false, loadErr: "", busy: false, err: "", tick: 0, languages: [], confMacroDialog: null, descriptionFormat: '',
                    maximized: false, restored: false, draftError: "", draftFailure: null, draftConflict: false,
                    submitMutationId: "", pendingSubmitHtml: "",
                    // 인라인 모드에서 사용자가 끌어 정한 본문 높이(px). null = 기본값.
                    // 최대화 모드에는 안 쓴다 — 거기선 창이 높이를 정한다.
                    hostH: loadEditorHeight(this.heightKey, this.initialHeight), resizing: false,
                    // 업로드 진행 — 몇 개 중 몇 번째, 지금 무엇을 올리는 중인가
                    upTotal: 0, upDone: 0, upName: "", upSize: "", upStart: 0, tickNow: 0,
                    // 파일을 이 에디터 위로 끌고 왔는가 — 테두리로 "여기에 놓으면 본문" 을 말한다
                    dragOver: false, dragDepth: 0,
                    // '' | 'jira' | 'confluence' — '/' 로 연 검색창
                    pick: "",
                    // AI 자동완성 — 팝업 상태. seed 는 "쓰던 글을 재료로 쓸까"다
                    aiOpen: false, aiPrompt: "", aiSeed: true, aiReplace: false, aiAsk: "",
                    aiPopStyle: {},   // fixed 배치 — 에디터 기준 중앙(absolute 는 overflow 에 잘리고 좌로 쏠렸다)
                    // LLM 연결값이 없으면 생성 대신 안내+[설정] — null=아직 확인 전
                    aiReady: null, aiWhy: "", aiSettings: false,
                    aiBusy: false, aiErr: "", aiNote: "",
                    mdTable: false, styleOpen: false, fontOpen: false,
                    colorOpen: false, bgOpen: false,   // 글자색·배경색 팔레트 열림
                    // 표 크기 선택 격자 — { r, c } 는 지금 손이 올라간 칸(미리보기)
                    tablePick: false, tpR: 0, tpC: 0 }; },
  async mounted() {
    this._pending = new Map();        // objectURL -> { blob, name }
    this._seq = 0;
    jiraBase();                       // 앱 URL(/browse/KEY)→실 Jira 주소 변환용. 미리 받아 둔다.
    let T;
    try { T = await loadTiptap(); this._T = T; }
    catch (e) {
      this.loadErr = userFacingFailure(e, "에디터를 불러오지 못했습니다. 네트워크를 확인한 뒤 에디터를 닫고 다시 열어 주세요.", {kind:'network'});
      return;
    }
    if (this._dead) return;
    ensureHljsTheme(document.documentElement.getAttribute("data-theme") === "dark");   // 구문강조 색 CSS
    this.languages = T.languages || [];
    const self = this;
    // 붙여넣기/드롭 이미지 → objectURL 삽입 + 추적(제출 시 업로드)
    const handleFiles = (files) => self.insertFiles(files);
    this._ed = new T.Editor({
      element: this.$refs.ed,
      extensions: createEditorExtensions(T, {
        host: this,
        sections: this.sections,
        ticketKey: this.ticketKey,
        mentionUsers: this.mentionUsers,
        placeholder: this.placeholder,
      }),
      content: normalizeAiHtml(this.sections ? liftSections(this.initial) : this.initial) || "",
      autofocus: true,
      editable: false,
      editorProps: {
        // 본문에 tkt-desc 를 부여 → 렌더된 댓글과 **같은 CSS**를 그대로 사용(인용·콜아웃 등 일치).
        // 에디터 전용 규칙(.cmt-ed-host .ProseMirror …)이 더 구체적이라 필요한 곳만 덮어쓴다.
        attributes: { class: "tkt-desc" },
        transformPastedHTML: html => self.kind === 'agentchat' || self.kind === 'confluence' ? html : normalizeAiHtml(html),
        handlePaste: (view, event) => {
          const cd = event.clipboardData;
          const html = cd && cd.getData && cd.getData("text/html");
          const txt = cd && cd.getData && cd.getData("text/plain");
          // Inside code, preserve literal pasted text. In particular tabs are not
          // spreadsheet columns and fences/URLs are not new blocks/badges here.
          if (self._ed.isActive("codeBlock")) return false;
          // Excel은 표와 PNG 미리보기를 함께 싣는다. 구조화된 표가 있으면 ProseMirror의 HTML
          // 파서가 처리하게 두고, HTML이 없는 TSV 셀 범위도 편집 가능한 표 노드로 복원한다.
          if (self.kind !== "agentchat" && hasClipboardTableHtml(html)) return false;
          if (self.kind !== "agentchat" && hasClipboardCodeHtml(html)) return false;
          // Plain-text fallbacks must not discard the richer HTML alternative.
          // Continue through file handling for mixed HTML + pasted-image payloads.
          const textOnly = !String(html || "").trim();
          const structural = self.kind !== 'agentchat' && self.kind !== 'confluence' && textOnly && markdownEditorHtml(txt);
          if (structural) {
            self._ed.chain().focus().insertContent(normalizeAiHtml(structural)).run();
            event.preventDefault(); return true;
          }
          const pastedCode = self.kind !== "agentchat" && textOnly && fencedCodeNodes(txt);
          if (pastedCode) {
            self._ed.chain().focus().insertContent(pastedCode).run();
            event.preventDefault(); return true;
          }
          const pastedTable = self.kind !== "agentchat" && textOnly && tsvTableNode(txt);
          if (pastedTable) {
            self._ed.chain().focus().insertContent(pastedTable).run();
            event.preventDefault(); return true;
          }
          const files = cd && cd.files;
          if (files && files.length && handleFiles(files, view)) { event.preventDefault(); return true; }
          // 순수 URL 붙여넣기 → 자동 링크(문서/웹). 읽기 렌더에서 앱이 Jira/Confluence 뱃지화.
          if (txt && URL_RE.test(txt.trim()) && self._ed.state.selection.empty) {
            const url = txt.trim();
            const norm = normalizeAppUrl(url);                     // 우리 앱 URL 이면 정규화
            const href = norm ? norm.href : url;
            // 외부 URL 이면 Confluence 슬러그 제목을 **즉시** 라벨로(백엔드 지연/실패·앵커와 무관하게
            // raw url 이 박히지 않게). 백엔드 조회가 성공하면 더 정확한 제목으로 덮어쓴다.
            const slug = norm ? null : confTitleFromUrl(url);
            const title0 = norm ? norm.title : (slug || url);
            self._ed.chain().focus().insertContent([
              { type: "linkBadge", attrs: { href, title: title0 } },
              { type: "text", text: " " },
            ]).run();
            if (norm && norm.key) {
              // Jira 티켓 — 키에 요약을 붙여 읽기 쉽게(렌더에서는 앱이 리치 티켓 뱃지로 바꾼다)
              api.ticketBadge(norm.key).then((bd) => {
                if (bd) updateBadgeTitle(self._ed, href, ticketLabel(norm.key, bd), norm.key);
              }).catch(() => { /* noop */ });
            } else if (!norm) {
              // 외부 URL — 라벨을 페이지 제목(문서 실제 title/og:title)으로. 실패하면 슬러그(또는 URL) 유지.
              api.linkTitle(url).then((r) => {
                if (r && r.title) updateBadgeTitle(self._ed, url, r.title, title0);
              }).catch(() => { /* noop */ });
            }
            event.preventDefault(); return true;
          }
          // ── 채팅 입력창은 **서식 없이** 받는다 ─────────────────────────
          // 웹·문서에서 복사한 글에는 인라인 배경색이 딸려오는데, 우리 textStyle 확장이
          // 그것을 흡수해 "드래그한 것 같은 하이라이팅"이 남는다(사용자 지적). 채팅에는
          // 서식 도구가 없어 지울 방법도 없다 — 애초에 글자만 받는다.
          if (self.kind === "agentchat" && txt) {
            const lines = txt.replace(/\r/g, "").split("\n");
            self._ed.chain().focus().insertContent(
              lines.map((ln, i) => (i ? [{ type: "hardBreak" }] : []).concat(
                ln ? [{ type: "text", text: ln }] : [])).flat()).run();
            event.preventDefault(); return true;
          }
          return false;
        },
        handleDrop: (view, event) => {
          const files = event.dataTransfer && event.dataTransfer.files;
          if (files && files.length && handleFiles(files, view)) { event.preventDefault(); return true; }
          return false;
        },
      },
      onSelectionUpdate: () => { self.tick++; },
      onTransaction: () => { self.tick++; },
      onUpdate: () => {
        self.tick++;
        // Successful submit cleanup may trigger editor transactions before Vue unmounts it.
        // Those transactions must not resurrect the just-deleted draft.
        if (self.busy && self._draftFinished) return;
        self._draftFinished = false;
        self.saveDraftSoon();
      },
    });
    if (this._dead) { try { this._ed.destroy(); } catch (e) { /* noop */ } return; }
    this._baseHtml = this._ed.getHTML();
    await this.restoreDraft();
    if (this._dead) return;
    this.initializeDescriptionTemplate();
    this._ed.setEditable(!this.readOnly);                         // 이전에 쓰다 만 내용 복원
    if (this.headingNumbering) this._ed.view.dispatch(this._ed.state.tr.setMeta("headingNumbering", true));
    // renderer reload/page hide는 Vue unmount보다 먼저 일어날 수 있다. 입력 debounce(700ms)가
    // 끝나기 전이어도 지금 보이는 HTML과 Blob을 즉시 IndexedDB에 넘겨 둔다.
    this._flushDraftOnExit = () => { if (!this._dead && this.draftKey()) this.flushDraft(); };
    this._flushDraftWhenHidden = () => {
      if (document.visibilityState === "hidden") this._flushDraftOnExit();
    };
    window.addEventListener("pagehide", this._flushDraftOnExit);
    document.addEventListener("visibilitychange", this._flushDraftWhenHidden);
    this.ready = true;
    if (this.kind === 'confluence') this._outline = editorOutline(this._ed, value => this.$emit('outline',value));
  },
  beforeUnmount() {
    this._outline?.destroy();
    clearTimeout(this._dt); this._dt = null;       // 제출/이동 뒤 예약 저장이 옛 초안을 되살리지 않게
    // route/dialog unmount는 await할 수 없지만 flushDraft는 첫 await 전에 HTML/Blob snapshot과
    // write promise를 만든다. 성공 제출 경로는 이 promise를 기다린 뒤 마지막 clear를 수행한다.
    if (this.draftKey() && this._ed) this.flushDraft();
    if (this._flushDraftOnExit) window.removeEventListener("pagehide", this._flushDraftOnExit);
    if (this._flushDraftWhenHidden) {
      document.removeEventListener("visibilitychange", this._flushDraftWhenHidden);
    }
    this._dead = true;
    if (this._upTick) { clearInterval(this._upTick); this._upTick = null; }   // 업로드 경과 타이머
    try { for (const u of this._pending.keys()) URL.revokeObjectURL(u); } catch (e) { /* noop */ }
    try { if (this._ed) this._ed.destroy(); } catch (e) { /* noop */ }
  },
  computed: {
    descriptionFormats: () => DESCRIPTION_FORMATS,
    STYLES: () => STYLES,
    FONTS: () => FONTS,
    COLORS: () => COLORS,
    BGCOLORS: () => BGCOLORS,
    curFont() {
      this.tick;
      const e = this._ed;
      if (e && e.isActive("textStyle", { fontFamily: FONTS[1].css })) return FONTS[1];
      return FONTS[0];
    },
    curStyle() {
      this.tick;                                   // 커서 이동/편집마다 다시 계산
      const e = this._ed;
      if (!e) return STYLES[0];
      for (const o of STYLES) {
        if (o.k === "p") continue;
        if (o.k === "code" && e.isActive("codeBlock")) return o;
        if (o.k === "quote" && e.isActive("blockquote")) return o;
        if (o.level && e.isActive("heading", { level: o.level })) return o;
      }
      return STYLES[0];
    },
    /** 올리는 동안 **무엇을 기다리는지** 말한다. prod 는 첨부 하나에 몇 초씩 걸려서,
     *  '저장 중…' 만 떠 있으면 멈춘 것처럼 느껴진다 — 몇 개 중 몇 번째인지가 그 차이를 만든다. */
    busyLabel() {
      if (!this.upTotal) return "저장 중…";
      const n = Math.min(this.upDone + 1, this.upTotal);
      // 큰 파일은 분 단위로 걸린다 — 크기와 **경과 시간**을 같이 보여 줘야 '멈춘 것' 으로
      // 오해하고 다시 누르지 않는다(리포트된 문제: 12MB 업로드 중 반복 제출).
      const el = this.upStart ? Math.round((this.tickNow - this.upStart) / 1000) : 0;
      return "첨부 " + n + "/" + this.upTotal
        + (this.upName ? " · " + this.upName : "")
        + (this.upSize ? " (" + this.upSize + ")" : "")
        + (el > 3 ? " · " + el + "초" : "");
    },
  },
  methods: {
    ...descriptionTemplateMethods,
    jumpToHeading(id) { this._outline?.jump(id); },
    openConfluenceMacro(name = "expand", position = null) {
      if (this.kind !== "confluence" || this.readOnly || this.busy) return;
      const node = position === null ? null : this._ed.state.doc.nodeAt(position);
      this._confMacroNode = node;
      this.confMacroDialog = { name, config: node?.attrs.config || {}, position };
    },
    applyConfluenceMacro({ name, config }) {
      const target = this.confMacroDialog, type = macroNodeType(name);
      if (target.position !== null) {
        const current = this._ed.state.doc.nodeAt(target.position);
        if (current !== this._confMacroNode) { this.err = userFacingFailure(null, '매크로 위치가 변경되었습니다. 설정을 다시 열어 주세요.', {kind:'validation'}); this.confMacroDialog = null; return; }
        this._ed.view.dispatch(this._ed.state.tr.setNodeMarkup(target.position, undefined, { macro: name, config }));
      } else {
        const content = type === "confluenceBlock" ? [{ type: "paragraph" }] : undefined;
        this._ed.chain().focus().insertContent({ type, attrs: { macro: name, config }, ...(content ? { content } : {}) }).run();
      }
      this.confMacroDialog = null; this._ed.commands.focus();
    },
    active(name, attrs) { this.tick; return this._ed && this._ed.isActive(name, attrs); },
    cmd(fn) { if (this._ed) { fn(this._ed.chain().focus()); this._ed.commands.focus(); } },
    /** 글자색 — 빈 값이면 해제(color 속성 제거). */
    setFontColor(c) {
      this.colorOpen = false;
      this.cmd((ch) => (c ? ch.setColor(c) : ch.unsetColor()).run());
    },
    /** 배경색(형광펜) — 빈 값이면 해제. */
    setFontBg(c) {
      this.bgOpen = false;
      this.cmd((ch) => (c ? ch.setBackgroundColor(c) : ch.unsetBackgroundColor()).run());
    },
    tbBold() { this.cmd((c) => c.toggleBold().run()); },
    tbItalic() { this.cmd((c) => c.toggleItalic().run()); },
    tbStrike() { this.cmd((c) => c.toggleStrike().run()); },
    tbCode() { this.cmd((c) => c.toggleCode().run()); },
    tbH(l) { this.cmd((c) => c.toggleHeading({ level: l }).run()); },
    /** 지금 커서가 놓인 블록 스타일(콤보 표시용). */
    setStyle(o) {
      this.styleOpen = false;
      this.cmd((c) => {
        if (o.k === "clear") {
          // 선택 범위(없으면 그 블록)의 **모든** 서식을 벗긴다: 인라인 마크(굵게·기울임·코드·
          // 글꼴·정렬 등) 제거 + 블록을 기본 문단으로. 붙여넣은 리치 텍스트를 본문으로 되돌릴 때.
          return c.unsetAllMarks().clearNodes().setParagraph()
                  .unsetFontFamily().setTextAlign("left").run();
        }
        if (o.k === "p") return c.setParagraph().run();
        if (o.k === "code") return c.toggleCodeBlock().run();
        if (o.k === "quote") return c.toggleBlockquote().run();
        return c.toggleHeading({ level: o.level }).run();
      });
    },
    tbBullet() { this.cmd((c) => c.toggleBulletList().run()); },
    tbTask() { this.cmd((c) => c.toggleTaskList().run()); },
    tbOrdered() { this.cmd((c) => c.toggleOrderedList().run()); },
    tbQuote() { this.cmd((c) => c.toggleBlockquote().run()); },
    tbCodeBlock() { this.cmd((c) => c.toggleCodeBlock().run()); },
    // 표 크기 선택 격자 — 8×8 칸. i(1~64)를 행/열로 환산.
    openTablePicker() { this.tablePick = true; this.tpR = 0; this.tpC = 0; },
    tpRowOf(i) { return Math.floor((i - 1) / 8) + 1; },
    tpColOf(i) { return ((i - 1) % 8) + 1; },
    insertTableSize(r, c) {
      this.tablePick = false;
      this.cmd((cmd) => cmd.insertTable({ rows: r, cols: c, withHeaderRow: true }).run());
    },
    isAlign(a) { this.tick; return !!(this._ed && this._ed.isActive({ textAlign: a })); },
    tbAlign(a) {
      // 이미 그 정렬이면 해제(기본=왼쪽)로 되돌린다 — 토글이 자연스럽다.
      const cur = this._ed && this._ed.isActive({ textAlign: a });
      this.cmd((c) => c.setTextAlign(cur ? "left" : a).run());
    },
    setFont(f) {
      this.fontOpen = false;
      this.cmd((c) => (f.css ? c.setFontFamily(f.css).run() : c.unsetFontFamily().run()));
    },
    /** 파싱된 마크다운 표({header, rows, align})를 **진짜 표 노드**로 넣는다.
     *  빈 표를 만든 뒤 셀을 채우는 것보다, HTML 로 한 번에 파싱해 넣는 게 정렬·헤더까지 정확하다. */
    insertMdTable(t) {
      this.mdTable = false;
      if (!t || !t.header || !this._ed) return;
      const esc = (x) => String(x == null ? "" : x)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      const th = t.header.map((h, i) =>
        '<th' + (t.align[i] ? ' style="text-align:' + t.align[i] + '"' : "") + ">" + esc(h) + "</th>").join("");
      const body = t.rows.map((row) =>
        "<tr>" + t.header.map((_, i) =>
          '<td' + (t.align[i] ? ' style="text-align:' + t.align[i] + '"' : "") + ">"
          + esc(row[i] || "") + "</td>").join("") + "</tr>").join("");
      const html = "<table><thead><tr>" + th + "</tr></thead><tbody>" + body + "</tbody></table><p></p>";
      this._ed.chain().focus().insertContent(html).run();
    },
    // 링크 = 원자적 뱃지 노드. 선택 텍스트가 있으면 그 텍스트가 제목이 된다.
    tbLink() {
      const ed = this._ed;
      if (!ed) return;
      const sel = ed.state.selection;
      const host = this.$refs.ed;
      if (ed.isActive("linkBadge")) {                       // 이미 뱃지 선택 → 제목·URL 수정
        const at = sel.from;
        const node = ed.state.doc.nodeAt(at);
        const dom = (host && host.querySelector("a.web-badge.ProseMirror-selectednode")) || host;
        openBadgeEditor(dom, (node && node.attrs) || {}, (title, href) => {
          ed.chain().focus().command(({ tr }) => {
            tr.setNodeMarkup(at, undefined, { href, title });
            return true;
          }).run();
        });
        return;
      }
      const selText = ed.state.doc.textBetween(sel.from, sel.to, " ").trim();
      openBadgeEditor(host, { title: selText, href: "" }, (title, href) => {
        ed.chain().focus().insertContentAt({ from: sel.from, to: sel.to },
          { type: "linkBadge", attrs: { href, title: title || href } }).run();
      });
    },
    tbImage() { this.$refs.file && this.$refs.file.click(); },
    /** '/jira' · '/confluence' — 검색창을 띄운다. 넣는 것은 아래 onPick 이 한다. */
    openPick(kind) { this.pick = kind; },
    /** 고른 티켓/문서를 **링크 뱃지**로 넣는다 — 붙여넣은 URL 과 같은 모양이어야
     *  읽는 쪽에서 무엇이 뭔지 갈리지 않는다(저장도 같은 [제목|주소]). */
    async onPick(it) {
      this.pick = "";
      let href = (it && it.url) || "";
      // 최근 티켓은 URL host가 달라져도 한 항목으로 유지하려고 /browse/KEY로 저장한다.
      // 에디터에 넣을 때는 공유 가능한 실 Jira 주소로 복원한다. 검색 결과가 URL을 누락한
      // 경우에도 key가 있으면 같은 경로로 복구해, 선택 성공 뒤 '주소 없음'이 되지 않게 한다.
      const key = (it && it.key) || "";
      if (key && (!href || /^\/browse\//i.test(href))) {
        const base = (await jiraBase()) || location.origin;
        href = base.replace(/\/+$/, "") + "/browse/" + key.toUpperCase();
      }
      if (!href) {
        // 예전엔 조용히 return 했다 — 사용자에겐 "골랐는데 아무 일도 안 일어남" 으로만 보이고,
        // 우리도 무엇이 없었는지 알 수 없었다. 주소가 없으면 그 사실을 말한다.
        pushToast({ kind: "error", title: "링크를 넣지 못했습니다",
                    context:'링크 삽입', publicMessage: "고른 항목에 주소가 없습니다. 다시 검색해 주세요." });
        return;
      }
      const title = key ? (key + " " + (it.title || "")).trim() : (it.title || href);
      this._ed.chain().focus()
        .insertContent([{ type: "linkBadge", attrs: { href, title } }, { type: "text", text: " " }])
        .run();
    },
    inCallout(t) { this.tick; return !!(this._ed && this._ed.isActive("callout", { type: t })); },
    tbCallout(t) { this.cmd((c) => c.toggleCallout(t).run()); },

    // ── AI 자동완성 ──────────────────────────────────────────────
    // 쓰기가 아니다 — 결과를 에디터에 꽂아 줄 뿐이고 저장은 사용자가 누른다.
    openAi() {
      this.aiOpen = true; this.aiErr = ""; this.aiNote = ""; this.aiAsk = "";
      // ── 배치: fixed + 에디터 기준 X축 중앙 (실측 지적 3: absolute(right:0)는
      //    ① 버튼이 왼쪽이라 팝업이 좌로 쏠리고 ② overflow/스택 컨텍스트에 가려지고
      //    ③ 320px 로 좁았다). fixed 는 어느 조상에도 잘리지 않는다.
      const host = (this.$el && (this.$el.querySelector(".cmt-ed-host") || this.$el));
      const btn = this.$refs.aiBtn;
      if (host && host.getBoundingClientRect) {
        const r = host.getBoundingClientRect();
        const b = btn && btn.getBoundingClientRect ? btn.getBoundingClientRect() : r;
        this.aiPopStyle = {
          position: "fixed",
          left: (r.left + r.width / 2) + "px",
          top: Math.min(b.bottom + 6, window.innerHeight - 260) + "px",
          transform: "translateX(-50%)",
          width: Math.max(360, Math.min(560, r.width - 24)) + "px",
          right: "auto",
        };
      }
      // 열 때마다 확인한다 — 설정 창에서 키를 막 넣고 돌아온 직후에도 맞아야 한다.
      agentApi.status()
        .then((s) => {
          this.aiReady = !!(s && s.llmReady);
          this.aiWhy = this.aiReady ? null : userFacingFailure(s,
            "AI 연결 설정에서 인증 정보와 모델을 확인해 주세요.", { service: "ai" });
        })
        .catch((error) => { this.aiReady = false; this.aiWhy = error; });
      this.$nextTick(() => this.$refs.aiInput && this.$refs.aiInput.focus());
    },
    async runAi() {
      const prompt = (this.aiPrompt || "").trim();
      const seed = this.aiSeed ? this.htmlNow() : "";
      if (!prompt && !seed) { this.aiErr = userFacingFailure(null, "무엇을 써 드릴지 적어 주세요.", { service: "ai", kind: "validation" }); return; }
      this.aiBusy = true; this.aiErr = ""; this.aiNote = "";
      // 생성이 도는 동안 ① 에디터를 잠가 사용자가 쓴 글과 섞이지 않게 하고
      // ② 창이 닫혀 결과가 통째로 사라지지 않게 막는다. **푸는 것은 finally 가 맡는다** —
      // 실패·예외 어느 쪽으로 끝나도 잠긴 채로 남으면 앱을 새로고침해야 한다.
      const unlock = beginBusy("AI가 작성 중");
      try { if (this._ed) this._ed.setEditable(false); } catch (_) { /* noop */ }
      try {
        const r = await agentApi.compose({
          ticketKey: this.ticketKey || "", kind: this.kind || "comment",
          prompt, seedHtml: seed,
        });
        if (!r || !r.ok) {
          // 모호 신호(needsInfo)는 오류가 아니라 **보완 요청**이다 — 팝업을 유지한 채
          // 무엇을 더 적으면 되는지 보여 준다(피드백 루프, 사용자 요청).
          if (r && r.needsInfo) { this.aiErr = ""; this.aiAsk = r.error || ""; }
          else { this.aiAsk = ""; this.aiErr = responseFailure(r, r?.status, "생성에 실패했습니다."); }
          return;
        }
        // 한 트랜잭션으로 넣는다 — Ctrl+Z 한 번에 통째로 되돌아가야 사용자가 부담 없이 쓴다.
        const ed = this._ed;
        if (!ed) return;
        const html = normalizeAiHtml(r.html);
        if (this.aiReplace) ed.chain().focus().clearContent().insertContent(html).run();
        else ed.chain().focus().insertContent(html).run();
        this.aiNote = r.note || "";
        this.aiOpen = false; this.aiPrompt = "";
        if (r.note) pushToast(r.note, "warn");
      } catch (e) {
        this.aiErr = e;
      } finally {
        this.aiBusy = false;
        try { if (this._ed) this._ed.setEditable(true); } catch (_) { /* noop */ }
        unlock();
        this.$nextTick(() => { try { this._ed && this._ed.commands.focus(); } catch (_) { /* noop */ } });
      }
    },
    htmlNow() {
      try { return this.htmlValue(); } catch (e) { return ""; }
    },
    hasBody() {
      const h = this.htmlNow();
      return !!h && h.replace(/<[^>]*>/g, "").trim().length > 0;
    },
    toggleMax() { this.maximized = !this.maximized; },

    // 드래그 안내. 본문 위 드롭은 ProseMirror handleDrop 이 먼저 처리한다. 다만 툴바·여백처럼
    // .cmt-editor 안이지만 ProseMirror 밖인 곳에 놓으면 편집기 handler가 호출되지 않는다.
    // 루트에서는 defaultPrevented 여부를 보고 **아직 처리되지 않은** 파일만 같은 insertFiles 경로로
    // 넘긴다. 상위 TicketDialog까지 전파하면 티켓 첨부로도 올라가므로 여기서 멈춘다.
    hasFiles(e) {
      const t = e.dataTransfer && e.dataTransfer.types;
      return !!t && Array.prototype.indexOf.call(t, "Files") >= 0;
    },
    onDragEnter(e) { if (this.hasFiles(e)) { this.dragDepth++; this.dragOver = true; } },
    onDragOver(e) {
      if (!this.hasFiles(e)) return;
      e.dataTransfer.dropEffect = "copy";
      this.dragOver = true;    // dragenter 를 놓치는 경로(자식 위로 바로 진입)가 있어 여기서도 켠다
    },
    onDragLeave() { this.dragDepth = Math.max(0, this.dragDepth - 1); if (!this.dragDepth) this.dragOver = false; },
    onDropFiles(e) {
      this.dragDepth = 0; this.dragOver = false;
      if (!this.hasFiles(e) || e.defaultPrevented) return;
      e.preventDefault();
      e.stopPropagation();
      this.insertFiles(e.dataTransfer.files);
    },

    /** 아래 손잡이를 끌어 본문 높이를 바꾼다(인라인 모드 전용).
     *  pointer 이벤트를 window에 걸어 손잡이 밖으로 나가도 끌림을 유지한다. */
    startResize(e) { this.startResizeFrom(e, 1); },
    /** 새 댓글 도크의 상단 경계용. 위로 끌수록 본문이 커진다. */
    startResizeFromTop(e) { this.startResizeFrom(e, -1); },
    startResizeFrom(e, direction) {
      if (this.maximized) return;
      const host = this.$refs.ed;
      if (!host) return;
      e.preventDefault();
      this.resizing = true;
      const startY = e.clientY;
      const startH = host.getBoundingClientRect().height;
      const move = (ev) => {
        const delta = direction * (ev.clientY - startY);
        const h = Math.max(EDITOR_HEIGHT_MIN, Math.min(EDITOR_HEIGHT_MAX, Math.round(startH + delta)));
        this.hostH = h;
      };
      const up = () => {
        this.resizing = false;
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        if (this.hostH) saveEditorHeight(this.heightKey, this.hostH);
        // ★ 드래그가 끝나면 브라우저가 click 을 한 번 더 쏜다. 그 click 이 바깥으로 올라가면
        //   오버레이의 '바깥 클릭 = 닫기' 에 걸려 **다이얼로그가 그냥 꺼진다**(실제로 겪었다).
        //   딱 한 번만 삼킨다 — 계속 막으면 다음 클릭까지 먹는다.
        window.addEventListener("click", (e) => { e.stopPropagation(); e.preventDefault(); },
                                { capture: true, once: true });
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    },
    /** 손잡이를 더블클릭하면 기본 높이로 되돌린다 — 잘못 늘렸을 때 되돌릴 길이 있어야 한다. */
    resetHeight() {
      this.hostH = validEditorHeight(this.initialHeight);
      try { localStorage.removeItem(this.heightKey); } catch (e) { /* noop */ }
    },
    inCodeBlock() { this.tick; return !!(this._ed && this._ed.isActive("codeBlock")); },
    codeLang() { this.tick; return (this._ed && this._ed.getAttributes("codeBlock").language) || ""; },
    /**
     * 선택기에 놓을 언어 목록 — **지금 코드블럭의 언어가 목록에 없으면 그것도 넣는다.**
     *
     * 옛 티켓의 코드블럭에는 우리가 등록하지 않은 언어(`text`·`plaintext`·대문자 표기 등)가
     * 붙어 있을 수 있다. 그때 <select> 의 값과 맞는 <option> 이 하나도 없으면 브라우저는
     * **빈 칸**을 보여 준다 — '(자동 감지)' 도 아니고 그 언어도 아닌, 아무 말도 안 하는 상태다
     * (리포트된 증상). 원래 값을 선택지로 넣어 주면 그대로 보이고, 건드리지 않는 한 보존된다.
     */
    codeLangs() {
      const cur = this.codeLang();
      const ls = this.languages || [];
      return cur && ls.indexOf(cur) < 0 ? [cur].concat(ls) : ls;
    },
    setCodeLang(e) {
      const lang = e.target.value;
      if (this._ed) this._ed.chain().focus().updateAttributes("codeBlock", { language: lang || null }).run();
    },
    inTable() { this.tick; return !!(this._ed && this._ed.isActive("table")); },
    tColBefore() { this.cmd((c) => c.addColumnBefore().run()); },
    tColAfter() { this.cmd((c) => c.addColumnAfter().run()); },
    tColDel() { this.cmd((c) => c.deleteColumn().run()); },
    tRowBefore() { this.cmd((c) => c.addRowBefore().run()); },
    tRowAfter() { this.cmd((c) => c.addRowAfter().run()); },
    tRowDel() { this.cmd((c) => c.deleteRow().run()); },
    tHeaderRow() { this.cmd((c) => c.toggleHeaderRow().run()); },
    tTableDel() { this.cmd((c) => c.deleteTable().run()); },
    onFile(e) {
      this.insertFiles(e.target.files);
      e.target.value = "";
    },

    /** 붙여넣기·드롭·파일 선택이 **모두 여기로** 온다 — 경로마다 따로 짜면 갈린다
     *  (실제로 선택 경로만 .txt 를 이미지로 넣고 있었다).
     *  제출 전까지는 아무것도 올리지 않는다: objectURL 로 본문에 자리만 잡아 두고, 제출할 때
     *  본문에 남아 있는 것만 업로드한다 — 넣었다 지운 파일이 첨부에 남지 않는다. */
    insertFiles(files) {
      if (!files || !files.length || !this._ed) return false;
      for (const f of files) {
        const url = URL.createObjectURL(f);
        if (f.type && f.type.startsWith("image/")) {
          // 이미지 — 그림 자체가 내용이라 본문에 그대로 그린다
          const ext = (f.type.split("/")[1] || "png").replace("jpeg", "jpg");
          const name = "paste-" + Date.now() + "-" + (++this._seq) + "." + ext;
          this._pending.set(url, { blob: f, name });
          this._ed.chain().focus().setImage({ src: url, alt: name }).run();
          this.applyFitWidth(url);              // 세로가 너무 길면 기본 상한으로 축소
        } else {
          // 그 외 파일 — "무엇이 붙어 있다" 는 사실이 내용이므로 칩으로 박는다.
          // ★ 원래 파일명을 그대로 쓴다. 이미지처럼 이름을 지어내면 '설계초안.txt' 가
          //   'paste-1784….plain' 이 돼 아무도 못 알아본다(실제로 그랬다).
          const name = f.name || ("file-" + Date.now() + "-" + (++this._seq));
          this._pending.set(url, { blob: f, name });
          this._ed.chain().focus()
            .insertContent({ type: "fileBadge", attrs: { href: url, name, size: f.size || 0 } })
            .insertContent(" ")
            .run();
        }
      }
      return true;
    },
    // 삽입된 이미지의 자연 크기를 재서 세로 상한을 넘으면 비율 유지로 width 지정.
    applyFitWidth(url) {
      fitWidth(url).then((w) => {
        if (!w || !this._ed || this._dead) return;
        const state = this._ed.state;
        let at = null;
        state.doc.descendants((n, pos) => {
          if (at === null && n.type.name === "image" && n.attrs.src === url && !n.attrs.width) at = pos;
        });
        if (at === null) return;
        const n = state.doc.nodeAt(at);
        if (!n) return;
        this._ed.view.dispatch(state.tr.setNodeMarkup(at, undefined,
          Object.assign({}, n.attrs, { width: w })));
      });
    },
    inImage() { this.tick; return !!(this._ed && this._ed.isActive("image")); },
    // 툴바 크기 조절 — 에디터 폭 대비 비율. pct 가 null 이면 원본(width 해제).
    imgWidth(pct) {
      if (!this._ed) return;
      let w = null;
      if (pct) {
        const host = this.$refs.ed && this.$refs.ed.querySelector(".ProseMirror");
        const base = host ? Math.max(120, host.clientWidth - 30) : 600;
        w = Math.max(48, Math.round(base * pct));
      }
      this._ed.chain().focus().updateAttributes("image", { width: w }).run();
    },
    // ── 작성 중 임시저장(IndexedDB, TTL 7일) — 가리기/이동해도 내용·이미지가 남는다 ──
    // Description/comment edits store their base HTML so changed server content requires a choice.
    ...editorDraftMethods,
    ...editorSubmissionMethods,
    // 바깥(생성 다이얼로그 등)에서 '설명을 쓸지' 판단용 — 글자·이미지·링크·체크박스 하나라도 있으면 false.
    isBlank() {
      if (!this._ed) return true;
      const text = (this._ed.getText() || "").trim();
      return !text && !/<img\b|<a\b|<input\b|<table\b|<pre\b|<blockquote\b|<h[1-6]\b|<hr\b/i
        .test(this._ed.getHTML());
    },
    /** 접힌 바용 한 줄 미리보기. 이미지·표·코드블록처럼 한 줄로 읽을 수 없는 노드는 제외한다. */
    previewText(limit = 160) {
      const host = this.$refs.ed && this.$refs.ed.querySelector(".ProseMirror");
      if (!host) return "";
      const clone = host.cloneNode(true);
      clone.querySelectorAll("img, table, pre, hr, .img-wrap, .tableWrapper").forEach((n) => n.remove());
      clone.querySelectorAll("p, div, li, blockquote, h1, h2, h3, h4").forEach((n) => n.append(" "));
      const text = (clone.textContent || "").replace(/\u200b/g, "").replace(/\s+/g, " ").trim();
      const max = Math.max(24, Number(limit) || 160);
      return text.length > max ? text.slice(0, max).trimEnd() + "…" : text;
    },
    focus() { try { if (this._ed) this._ed.commands.focus(); } catch (_) { /* noop */ } },
    // Creation dialogs use this snapshot in the initial create request. Keep the editor
    // implementation private and expose only the serializable value and pending state.
    htmlValue() { return this._ed && !this.isDescriptionTemplate() ? this._ed.getHTML() : ""; },
    hasPendingUploads() { return !!(this._pending && this._pending.size); },
    async submit() {
      if (this.busy || !this.ready || this.draftConflict || !this._ed) return;
      // An uncertain retry must send byte-for-byte the same logical body used by the first POST.
      // The visible editor can be reconstructed from a draft, but async badge/title enrichment
      // must not silently change the receipt fingerprint between attempts.
      let html = this.pendingSubmitHtml || this.htmlValue();
      // 안전망 — 앱 주소로 남은 티켓 링크(붙여넣기가 health 응답보다 빨랐던 경우)는 실 Jira 주소로.
      // 저장된 댓글은 다른 사람도 읽는다: localhost 링크로 남기면 안 된다.
      const jiraOrigin = await jiraBase();
      if (jiraOrigin) {
        const port = location.port ? ":" + location.port : "";
        const re = new RegExp("https?://(?:localhost|127\\.0\\.0\\.1|\\[::1\\])" + port
                              + "(/browse/[A-Za-z][A-Za-z0-9]*-\\d+)", "g");
        html = html.replace(re, jiraOrigin.replace(/\/+$/, "") + "$1");
      }
      const text = (this._ed.getText() || "").trim();
      if (!hasEditorContent(html)) {
        if (!this.allowEmpty) { this.err = userFacingFailure(null, '내용을 입력하세요.', {kind:'validation'}); return; }
        html = "";
      }
      if (this.submitAdapter) return this.submitWithAdapter(html, jiraOrigin);
      this.busy = true; this.err = "";
      const uploaded = [];       // 이번 시도에서 새로 올린 첨부 id(확정 실패 때만 롤백)
      const failed = [];                               // UPLOAD_TRIES 회 재시도 후에도 못 올린 파일 이름
      // 올릴 것부터 센다 — prod 는 첨부 하나에 몇 초씩 걸린다. 몇 개 중 몇 번째인지 모르면
      // 그 몇 초가 '멈춘 것' 으로 느껴진다.
      const queue = [];
      for (const [url, info] of this._pending) if (html.includes(url)) queue.push([url, info]);
      this.upTotal = queue.length;
      this.upDone = 0;
      this.upStart = Date.now();
      // 1초마다 경과 시간을 갱신한다(라벨이 살아 있어야 '진행 중'으로 읽힌다).
      this._upTick = setInterval(() => { this.tickNow = Date.now(); }, 1000);
      this._ed.setEditable(false);
      try {
        for (const [url, info] of queue) {
          this.upName = info.name;
          this.upSize = fmtSize((info.blob && info.blob.size) || 0);
          const file = new File([info.blob], info.name,
                                { type: (info.blob && info.blob.type) || "application/octet-stream" });
          // 최대 UPLOAD_TRIES 회까지 다시 올려 본다 — 간헐 실패(네트워크/세션)로 파일을 버리지 않게.
          let res = info.uploaded || null;          // 댓글 응답만 유실됐으면 같은 첨부를 다시 올리지 않는다
          let uncertainUpload = null;
          if (!res) {
            if (!info.uploadMutationId) info.uploadMutationId = newMutationId("attachment");
            for (let attempt = 1; attempt <= UPLOAD_TRIES; attempt++) {
              try { res = await api.attachmentUpload(this.ticketKey, file, info.uploadMutationId); break; }
              catch (e) {
                if (e && (e.uncertain || e.needLogin || e.authRecovered || e.authRecoveryPending)) { uncertainUpload = e; break; }
                if (attempt < UPLOAD_TRIES) {                      // 아직 기회가 남았으면 잠깐 뒤 재시도
                  this.upName = info.name + " (재시도 " + attempt + "/" + (UPLOAD_TRIES - 1) + ")";
                  await sleep(400 * attempt);                      // 점점 더 기다렸다 다시(백오프)
                }
              }
            }
          }
          if (!res && uncertainUpload) throw uncertainUpload;
          if (res) {
            if (!info.uploaded) uploaded.push(res.id);
            info.uploaded = res;
            // objectURL → **첨부 콘텐츠 경로**(/secure/attachment/{id}/{name}). 파일명만 박으면
            // html 모드(prod)에서 <img src="name"> 가 앱 오리진 상대경로가 돼 이미지가 엑박이 된다.
            // 경로로 두면 렌더가 실제 첨부로 풀고(프록시 재작성), wiki 모드는 저장 시 !name! 로 축약한다.
            html = html.split(url).join(res.path || res.filename);
          } else {
            failed.push(info.name);                               // 끝내 실패 — 본문에서 참조를 걷어낸다
            html = stripPendingRef(html, url);
          }
          this.upDone += 1;
        }
        this.upName = ""; this.upSize = "";              // 이제 본문/댓글 자체를 올린다
        clearInterval(this._upTick); this._upTick = null;
        // 올릴 게 파일뿐이었는데 전부 실패 — 저장할 본문이 없다. 알리고 끝낸다(_pending 은 남겨
        // 사용자가 다시 [등록]으로 재시도할 수 있게). text 는 사용자가 친 글자(파일 참조 제거와 무관).
        if (!text && uploaded.length === 0 && failed.length) {
          this.err = userFacingFailure(failed, '첨부 파일을 업로드하지 못해 본문을 저장하지 않았습니다. 연결 상태와 상세 정보를 확인한 뒤 다시 진행해 주세요.', {service:'jira'});
          return;                                                 // finally 가 busy=false
        }
        // 새 댓글만 논리 요청 id를 유지한다. 서버 응답이 유실되어도 같은 id로 재시도하면 Jira를
        // 먼저 대조하므로 중복 댓글을 만들지 않는다. 수정/본문은 기존 PUT 경로를 그대로 쓴다.
        if (this.kind === "comment" && !this.initial && !this.submitMutationId) {
          this.submitMutationId = newMutationId("comment");
        }
        // Persist the logical write id and any attachments that already succeeded *before* the
        // comment request. If its response is lost, a refresh can safely reconcile the same write
        // without uploading the same image or posting the same comment again.
        this.pendingSubmitHtml = html;
        if (this.draftScopeName() && await this.flushDraft() === false) throw new Error(this.draftError);
        await this.submitFn(html, this.submitMutationId || null);
        await this.finishSubmission();
        // 본문 저장까지 성공한 뒤에야 '일부 파일 실패'를 알린다 — 본문은 확실히 저장됐고, 어떤
        // 파일이 빠졌는지 우하단 알림으로 분명히 남긴다(다이얼로그가 닫혀도 보이도록 토스트로).
        if (failed.length) {
          const failure = userFacingFailure(failed, '본문은 저장되었지만 일부 첨부 파일을 업로드하지 못했습니다. 저장된 본문을 확인하고 실패한 첨부만 다시 처리해 주세요.', {service:'jira',partial:true});
          pushToast({ kind: "error", icon: "⚠", title: "파일 업로드 실패",
                      context:'첨부 파일 업로드', error:failure });
          this.err = failure;
        }
        this.$emit("submitted");
      } catch (e) {
        // timeout/응답 유실이면 댓글은 이미 생성됐을 수 있다. 이때 첨부를 지우면 게시된 댓글의
        // 이미지가 즉시 깨지고, 재시도에서 또 업로드된다. 확인 가능한 실패에만 롤백한다.
        const preserveUpload = !!(e && (e.uncertain || e.needLogin || e.authRecovered || e.authRecoveryPending));
        if (preserveUpload && this.draftKey()) await this.flushDraft();
        if (!preserveUpload) {
          for (const id of uploaded) {
            let removed = false;
            try { await api.attachmentDelete(this.ticketKey, id); removed = true; } catch (_) { /* noop */ }
            if (removed) {
              for (const info of this._pending.values()) {
                if (info.uploaded && String(info.uploaded.id) === String(id)) {
                  info.uploaded = null;
                  // The old mutation receipt points at the now-deleted attachment. A retry needs
                  // a fresh logical upload id or it could restore a broken attachment path.
                  info.uploadMutationId = "";
                }
              }
            }
          }
          this.submitMutationId = "";
          this.pendingSubmitHtml = "";
          // Persist the rollback too. Otherwise reopening the editor could restore the deleted
          // attachment ids and the old mutation id, producing a broken image on the next submit.
          if (this.draftKey()) await this.flushDraft();
        }
        this.err = e;
      } finally {
        if (this._ed && !this._dead) this._ed.setEditable(true);
        this.busy = false;
      }
    },
  },
  template: COMMENT_EDITOR_TEMPLATE,
};
