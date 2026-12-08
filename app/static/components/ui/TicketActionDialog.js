import { api } from '../../lib/api.js';
import DialogNoticeScope from './DialogNoticeScope.js';
import RequestNotice from './RequestNotice.js';
import { userFacingFailure } from '../../lib/requestFailure.js';
import { newMutationId } from '../../lib/mutationId.js';
import { formDraft } from '../../lib/formDraft.js';
import { pushToast } from '../../lib/toast.js';

export default {
  name: 'TicketActionDialog',
  components: { DialogNoticeScope, RequestNotice },
  props: { ticketKey: String, summary: String, action: String },
  emits: ['close', 'done'],
  mixins: [formDraft(function () { return 'ticket-action:' + this.action + ':' + this.ticketKey; },
    ['summaryDraft', 'includeChildren', 'deleteSubtasks', 'createMutationId', 'pendingPayload', 'mayHaveCommitted'])],
  data() { return { summaryDraft: ('복제 - ' + (this.summary || this.ticketKey)).slice(0, 255),
    includeChildren: false, deleteSubtasks: false, busy: false, err: '',
    createMutationId: '', pendingPayload: null, mayHaveCommitted: false }; },
  mounted() {
    this._onEscape = event => {
      if (event.key === 'Escape') { event.stopImmediatePropagation(); this.close(); }
      if (event.key === 'Tab') {
        const form = this.$refs.dialog;
        const controls = [...form.querySelectorAll('button:not(:disabled), input:not(:disabled)')];
        const first = controls[0], last = controls[controls.length - 1];
        if (!first) { event.preventDefault(); return; }
        if (!form.contains(document.activeElement) || (event.shiftKey && document.activeElement === first)) {
          event.preventDefault(); (event.shiftKey ? last : first).focus();
        } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
      }
    };
    document.addEventListener('keydown', this._onEscape, true);
    this.$nextTick(() => (this.$refs.title || this.$refs.cancel)?.focus());
    this._formReady.then(() => { if (this.pendingPayload) this.mayHaveCommitted = true; }).catch(() => {});
  },
  unmounted() { document.removeEventListener('keydown', this._onEscape, true); },
  methods: {
    close() { if (!this.busy) this.preserveAndClose(); },
    async submit() {
      if (this.busy) return;
      await this._formReady;
      if (!this.pendingPayload) {
        if (this.action === 'clone' && !this.summaryDraft.trim()) { this.err = userFacingFailure(null, '새 티켓 제목을 입력해 주세요.', {kind:'validation'}); return; }
        this.createMutationId = newMutationId(this.action);
        this.pendingPayload = this.action === 'clone'
          ? { summary: this.summaryDraft.trim(), includeChildren: this.includeChildren, clientMutationId: this.createMutationId }
          : { deleteSubtasks: this.deleteSubtasks, clientMutationId: this.createMutationId };
      }
      this.busy = true; this.err = '';
      try {
        await this.flushFormDraft();
        const result = this.action === 'clone'
          ? await api.cloneTicket(this.ticketKey, this.pendingPayload)
          : await api.deleteTicket(this.ticketKey, this.pendingPayload);
        if (!result?.ok) throw new Error(result?.error || '반영 여부를 확인하지 못했습니다.');
        await this.finishFormDraft(true);
        const affected = this.action === 'delete' ? [this.ticketKey, ...(result.deletedKeys || [])] : [this.ticketKey];
        for (const key of new Set(affected)) window.dispatchEvent(new CustomEvent('ticket-changed', {
          detail: { key, deleted: this.action === 'delete' } }));
        pushToast({ kind: 'success', title: this.action === 'clone' ? '티켓 복제 완료' : '티켓 삭제 완료',
          message: this.action === 'clone' ? result.key + ' · ' + result.created.length + '건 생성' : this.ticketKey });
        this.$emit('done', result);
        this.$emit('close');
        if (this.action === 'clone') window.dispatchEvent(new CustomEvent('lake-open-ticket', { detail: { key: result.key } }));
      } catch (error) {
        this.err = error;
        this.mayHaveCommitted = this.mayHaveCommitted || !!error.uncertain;
        if (!this.mayHaveCommitted && !error.needLogin && !error.authRecovered && !error.authRecoveryPending) {
          this.pendingPayload = null; this.createMutationId = '';
        }
      } finally { this.busy = false; }
    },
  },
  template: `<Teleport to="body"><div class="ticket-action-overlay" @click.self="close">
    <form ref="dialog" class="ticket-action-dialog" role="dialog" aria-modal="true" :aria-busy="busy"
          :aria-label="action === 'clone' ? '티켓 복제' : '티켓 삭제'" @submit.prevent="submit">
      <header><h2>{{ action === 'clone' ? '티켓 복제' : '티켓 삭제' }}</h2><span>{{ ticketKey }}</span>
        <button type="button" class="tb-btn" :disabled="busy" @click="close" aria-label="닫기">✕</button></header>
      <DialogNoticeScope>
      <template v-if="action === 'clone'">
        <label class="ticket-action-title">새 티켓 제목<input ref="title" v-model="summaryDraft" maxlength="255"
          :disabled="busy || !!pendingPayload" required></label>
        <label><input type="checkbox" v-model="includeChildren" :disabled="busy || !!pendingPayload">하위 티켓도 복제</label>
        <p>설명과 생성 가능한 주요 필드를 가져옵니다. 하위 티켓을 포함하면 새 부모에 연결합니다.</p>
        <p class="muted">새 티켓은 초기 상태로 생성되며, 댓글·변경 이력·작업 기록·첨부 파일은 복제하지 않습니다.</p>
      </template>
      <template v-else>
        <p><strong>{{ summary || ticketKey }}</strong></p><p>삭제한 티켓은 되돌릴 수 없습니다.</p>
        <label><input type="checkbox" v-model="deleteSubtasks" :disabled="busy || !!pendingPayload">Sub-task도 함께 삭제</label>
        <p class="muted">Sub-task가 있으면 이 옵션을 선택해야 삭제할 수 있습니다. Epic에 연결된 일반 티켓은 삭제 범위에 포함되지 않습니다.</p>
      </template>
      <RequestNotice :error="err || formDraftFailure || formDraftError" operation="write" context="티켓 작업" :busy="busy" />
      <footer><span v-if="busy" role="status">{{ action === 'clone' ? '복제하고 있습니다…' : '삭제 결과를 확인하고 있습니다…' }}</span>
        <button ref="cancel" type="button" class="tb-btn" :disabled="busy" @click="close">취소</button>
        <button type="submit" class="tb-btn action-submit" :class="{danger: action === 'delete'}" :disabled="busy || !formDraftReady">
          {{ busy ? '처리 중…' : pendingPayload ? '같은 요청으로 다시 확인' : action === 'clone' ? '복제' : '삭제' }}</button></footer>
      </DialogNoticeScope>
    </form></div></Teleport>`,
};
