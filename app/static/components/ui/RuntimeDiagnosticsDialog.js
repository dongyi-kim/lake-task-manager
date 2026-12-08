import { api } from "../../lib/api.js";
import DialogNoticeScope from './DialogNoticeScope.js';
import { copyText } from "../../lib/ticketlink.js";
import RequestNotice from "./RequestNotice.js";

const EVENTS = {
  component_failed: "오류 감지", runtime_stalled: "응답 지연", runtime_responsive: "응답 회복",
  worker_started: "앱 시작", worker_stopped: "앱 중지", worker_spawned: "앱 실행", worker_checkpoint: "실행 확인",
  worker_exit: "앱 종료", worker_recovery: "앱 복구", worker_cooldown: "복구 대기",
  worker_spawn_failed: "앱 실행 실패", fatal_error: "프로세스 오류",
  browser_recovery_started: "앱 창 복구", browser_recovery_completed: "앱 창 복구 완료",
  browser_recovery_failed: "앱 창 복구 실패", browser_recovery_cancelled: "앱 창 복구 중지",
  mcp_recovery_started: "MCP 복구", mcp_recovery_completed: "MCP 복구 완료",
  mcp_recovery_failed: "MCP 복구 실패", mcp_worker_started: "MCP 시작",
};
const KINDS = { abnormal_exit: "비정상 종료", native_crash: "네이티브 오류", unclean_exit: "종료 확인 필요", normal_exit: "정상 종료" };

export default {
  name: "RuntimeDiagnosticsDialog",
  components: { DialogNoticeScope, RequestNotice },
  emits: ["close"],
  data: () => ({ files: [], incidents: [], records: [], windowInfo: null, selectedAt: "", localTime: "",
    truncated: false, loading: false, error: "", requestError: null, requestedAt: null, copyNotice: "", expanded: {} }),
  computed: {
    currentIncident() {
      return this.incidents.find(row => new Date(row.at).getTime() === new Date(this.windowInfo?.at).getTime());
    },
    timeLabel() {
      const source = this.currentIncident?.timeSource;
      return source === "last_seen" ? "마지막 실행 확인 시각" : source === "file_modified" ? "오류 파일 기록 시각"
        : this.currentIncident?.kind === "abnormal_exit" ? "종료 감지 시각" : "선택한 발생 시각";
    },
    explanation() {
      const source = this.currentIncident?.timeSource;
      return source === "last_seen" ? "정상 종료 기록이 없습니다. 마지막 실행 확인 시각을 기준으로 표시하며 종료 원인은 확인되지 않았습니다."
        : source === "file_modified" ? "네이티브 오류 파일이 마지막으로 기록된 시각입니다. 실제 종료 시각과 차이가 있을 수 있습니다." : "";
    },
  },
  mounted() {
    this._alive = true;
    this._requestId = 0;
    this._previousFocus = document.activeElement;
    document.addEventListener("keydown", this._keyHandler = event => this.keydown(event), true);
    this.$nextTick(() => this.$refs.closeButton?.focus());
    this.load();
  },
  unmounted() {
    this._alive = false;
    this._controller?.abort();
    document.removeEventListener("keydown", this._keyHandler, true);
    if (this._previousFocus?.isConnected) this._previousFocus.focus();
  },
  methods: {
    async load(at = this.windowInfo?.at) {
      this._controller?.abort();
      const controller = this._controller = new AbortController(), requestId = ++this._requestId;
      this.loading = true; this.error = ""; this.requestError = null; this.requestedAt = at;
      try {
        const state = await api.raw(this.incidentUrl(at), { signal: controller.signal });
        if (!this._alive || requestId !== this._requestId) return;
        this.files = state.files || []; this.records = state.records || [];
        this.incidents = state.incidents || []; this.windowInfo = state.window || null;
        this.selectedAt = this.currentIncident?.at || "";
        if (this.windowInfo) {
          const date = new Date(this.windowInfo.at);
          this.localTime = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
        }
        this.expanded = {}; this.copyNotice = "";
        this.truncated = !!state.truncated;
      } catch (error) {
        if (this._alive && requestId === this._requestId) {
          this.requestError = error;
          this.selectedAt = this.currentIncident?.at || "";
        }
      } finally { if (this._alive && requestId === this._requestId) this.loading = false; }
    },
    findTime() {
      const date = new Date(this.localTime);
      if (Number.isNaN(date.getTime())) { this.error = "발생 시각을 선택해 주세요."; return; }
      this.load(date.toISOString());
    },
    async copy() {
      const bundle = { incidents: this.incidents, window: this.windowInfo, records: this.records, truncated: this.truncated };
      const ok = await copyText(JSON.stringify(bundle, null, 2));
      if (this._alive) this.copyNotice = ok ? "전후 기록을 복사했습니다." : "복사하지 못했습니다. 다운로드를 이용해 주세요.";
    },
    incidentLabel(row) { return KINDS[row.kind] || "종료 기록"; },
    label(row) { return EVENTS[row.event] || row.event; },
    timestamp(value) {
      const date = new Date(value);
      return !value || Number.isNaN(date.getTime()) ? "시각 미확인" : date.toLocaleString("ko-KR");
    },
    details(row) {
      const { at, event, file, ...fields } = row;
      return JSON.stringify(fields, null, 2);
    },
    downloadUrl(name) { return "/api/app/diagnostics/" + encodeURIComponent(name) + "/download"; },
    incidentUrl(at, download = false) {
      const query = new URLSearchParams({ view: "incidents" });
      if (at) query.set("at", at);
      if (download) query.set("download", "1");
      return "/api/app/diagnostics?" + query;
    },
    keydown(event) {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); this.$emit("close"); }
      if (event.key !== "Tab") return;
      const controls = [...this.$refs.dialog.querySelectorAll("button, a, summary, input, select")]
        .filter(element => !element.matches(":disabled") && element.getClientRects().length);
      const first = controls[0], last = controls.at(-1);
      if (event.shiftKey && (document.activeElement === first || !this.$refs.dialog.contains(document.activeElement))) {
        event.preventDefault(); last?.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !this.$refs.dialog.contains(document.activeElement))) {
        event.preventDefault(); first?.focus();
      }
    },
  },
  template: `<Teleport to="body"><div class="ag-back" @click.self="$emit('close')">
    <section class="ag-dlg" ref="dialog" role="dialog" aria-modal="true" aria-labelledby="runtime-diagnostics-title"
             :aria-busy="loading" style="width:min(760px,94vw);max-height:90vh;overflow:auto;padding:24px;gap:16px;word-break:keep-all;overflow-wrap:anywhere">
      <header style="display:flex;align-items:start;justify-content:space-between;gap:16px">
        <div><h2 id="runtime-diagnostics-title" style="margin:0 0 8px">오류 기록</h2>
          <p style="margin:0">최근 종료를 고르면 전후 기록을 확인하고 복사·다운로드할 수 있습니다.</p></div>
        <button class="btn" ref="closeButton" aria-label="오류 기록 닫기" style="flex-shrink:0;white-space:nowrap" @click="$emit('close')">닫기</button>
      </header>
      <DialogNoticeScope>
      <p style="margin:0;color:var(--muted)">오류 종류와 실행 위치를 표시합니다. 티켓 본문과 인증 정보는 기록하지 않습니다.</p>
      <label v-if="incidents.length" style="display:grid;gap:6px">최근 종료
        <select v-model="selectedAt" aria-label="최근 종료" @change="load(selectedAt || undefined)" style="width:100%;min-width:0">
          <option value="" disabled>직접 선택한 발생 시각</option>
          <option v-for="item in incidents" :key="item.id" :value="item.at">{{ incidentLabel(item) }} · {{ timestamp(item.at) }}</option>
        </select>
      </label>
      <form @submit.prevent="findTime" style="display:flex;align-items:end;flex-wrap:wrap;gap:8px">
        <label style="display:grid;gap:6px">발생 시각 (이 컴퓨터 기준)
          <input type="datetime-local" v-model="localTime" aria-label="발생 시각" required style="max-width:100%;min-width:0">
        </label>
        <button class="btn" type="submit">시각으로 찾기</button>
        <button class="btn" type="button" :disabled="loading" @click="load()">{{ loading ? '불러오는 중…' : '새로고침' }}</button>
      </form>
      <div v-if="windowInfo" style="display:grid;gap:6px">
        <strong>{{ timeLabel }} · {{ timestamp(windowInfo.at) }}</strong>
        <p v-if="explanation" style="margin:0">{{ explanation }}</p>
        <p style="margin:0;color:var(--muted)">{{ timestamp(windowInfo.from) }} ~ {{ timestamp(windowInfo.to) }} (전 5분 · 후 2분)</p>
      </div>
      <div v-if="records.length" style="display:flex;flex-wrap:wrap;align-items:center;gap:12px">
        <button class="btn" @click="copy">전후 기록 복사</button>
        <a :href="incidentUrl(windowInfo?.at, true)" download>전후 기록 다운로드</a>
      </div>
      <p v-if="copyNotice" role="status" style="margin:0">{{ copyNotice }}</p>
      <p v-if="truncated" style="margin:0;color:var(--muted)">표시량을 제한했습니다. 선택 시각에 가까운 기록부터 포함하며, 다운로드에도 같은 제한을 적용합니다.</p>
      <p v-if="error" role="alert" style="margin:0;color:var(--red,#c0392b)">{{ error }}</p>
      <RequestNotice :error="requestError" service="app" context="오류 기록" :retry="() => load(requestedAt)" :busy="loading" :cached="!!windowInfo" />
      <p v-if="!loading && !error && !requestError && !records.length" role="status">저장된 오류·복구 기록이 없습니다.</p>
      <details v-if="files.length"><summary style="cursor:pointer">파일별 다운로드</summary>
        <div aria-label="오류 기록 다운로드" style="display:flex;flex-wrap:wrap;gap:8px 16px;padding-top:8px">
          <a v-for="file in files" :key="file.name" :href="downloadUrl(file.name)" download
             :aria-label="file.name + ' 다운로드'">{{ file.name }} 다운로드</a>
        </div>
      </details>
      <ol v-if="records.length" aria-label="최근 오류와 복구" style="list-style:none;margin:0;padding:0">
        <li v-for="(row,index) in records" :key="row.file + ':' + index" style="padding:12px 0;border-top:1px solid var(--line)">
          <details :open="!!expanded[index]" @toggle="expanded[index] = $event.target.open"><summary style="cursor:pointer;line-height:1.7">
            <time :datetime="row.at">{{ timestamp(row.at) }}</time> · {{ label(row) }}
            <span v-if="row.component"> · {{ row.component }}</span><span v-if="row.errorType"> · {{ row.errorType }}</span>
          </summary>
          <p style="color:var(--muted);margin:8px 0">{{ row.file }}</p>
          <pre v-if="expanded[index]" style="white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;line-height:1.6;margin:0">{{ details(row) }}</pre>
          </details>
        </li>
      </ol>
      </DialogNoticeScope>
    </section></div></Teleport>`,
};
