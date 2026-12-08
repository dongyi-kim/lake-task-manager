// UserPickDialog.js — 사람 한 명 고르기(담당자 변경).
//
// 전이 화면의 담당자 칸과 **같은 규칙**을 쓴다: 자유 입력이 아니라 목록에서 고르고, 전체
// 표시이름(본명 + 소속)을 보여 준다 — 동명이인이 있으면 본명만으론 누구인지 못 고른다.
// 빈 검색어에서는 이 티켓 관련자가 먼저 뜬다(서버가 티켓 key 로 판단).
import Avatar from "./Avatar.js";
import DialogNoticeScope from './DialogNoticeScope.js';
import RequestNotice from "./RequestNotice.js";
import { fromBackdrop } from "../../lib/backdrop.js";
import { createUserTypeahead, defaultUserSuggestions, rememberUser } from "../../lib/userSuggestions.js";

export default {
  name: "UserPickDialog",
  components: { DialogNoticeScope, Avatar, RequestNotice },
  props: { ticket: { type: String, required: true }, current: { type: String, default: "" } },
  emits: ["close", "pick"],
  data() { return { q: "", who: defaultUserSuggestions([], []), hi: 0, loading: true, error: null, failedQuery: null }; },
  mounted() {
    this._alive = true;
    // ★ allowEmpty 없이는 빈 검색어에서 무조건 빈 목록이라 창을 열자마자 아무것도 안 보인다.
    this._ta = createUserTypeahead(this.ticket, [], { onError: (error, q) => {
      if (this._alive && this.q.trim() === q) { this.error = error; this.failedQuery = q; this.loading = false; }
    } });
    this.search("");
    this.$nextTick(() => { const el = this.$refs.q; if (el) el.focus(); });
  },
  unmounted() { this._alive = false; this._ta.cancel(); },
  methods: {
    // 드래그가 창 밖에서 끝났을 뿐인데 닫히지 않게 — lib/backdrop.js 참고
    fromBackdrop,
    search(q) {
      this.loading = true; this.hi = 0;
      if (String(q || "").trim() !== this.failedQuery) this.error = null;
      if (!String(q || "").trim()) this.who = defaultUserSuggestions([], []);
      return this._ta.run(q).then((r) => {
        if (r) { this.who = r.slice(0, 12); this.error = null; this.failedQuery = null; this.loading = false; }
      }).catch((e) => { this.loading = false; this.error = e; });
    },
    pick(u) { rememberUser(u); this.$emit("pick", u); },
    onKey(e) {
      if (e.key === "ArrowDown") { e.preventDefault(); this.hi = (this.hi + 1) % (this.who.length || 1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); this.hi = (this.hi + this.who.length - 1) % (this.who.length || 1); }
      else if (e.key === "Enter" && this.who[this.hi]) { e.preventDefault(); this.pick(this.who[this.hi]); }
    },
  },
  template: `
  <div class="trx-ov" @click.self="fromBackdrop($event) && $emit('close')">
    <div class="trx up">
      <div class="trx-h"><b>담당자 변경</b><span class="trx-key">{{ ticket }}</span>
        <button class="trx-x" @click="$emit('close')" title="닫기">×</button></div>
      <DialogNoticeScope inset>
      <div class="up-b">
        <input ref="q" :value="q" @input="q = $event.target.value; search($event.target.value)"
               @keydown="onKey" placeholder="이름 또는 사번으로 검색">
        <div class="up-list">
          <RequestNotice :error="error" service="jira" context="담당자 검색" :retry="() => search(q)" :busy="loading" :cached="!!who.length" />
          <button v-for="(u, i) in who" :key="u.id" class="up-i"
                  :class="{ hi: i === hi, cur: u.id === current }"
                  @click="pick(u)" @mouseenter="hi = i">
            <Avatar :user="u.id" :name="u.display || u.name" :size="24" />
            <span>{{ u.display || u.name }}</span>
            <em>{{ u.id }}</em>
            <i v-if="u.id === current" title="현재 담당자">현재</i>
          </button>
          <div v-if="!who.length && !error" class="tkm-note">{{ loading ? '찾는 중…' : '결과가 없습니다.' }}</div>
        </div>
      </div>
      </DialogNoticeScope>
    </div>
  </div>`,
};
