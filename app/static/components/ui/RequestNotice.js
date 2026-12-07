import { requestFailure } from '../../lib/requestFailure.js';

export default {
  name: 'RequestNotice',
  props: {
    error: { type: [Object, String], default: null },
    service: { type: String, default: 'jira' },
    context: { type: String, default: '' },
    operation: { type: String, default: 'read' },
    retry: Function,
    check: Function,
    retryLabel: { type: String, default: '' },
    cached: Boolean,
    busy: Boolean,
  },
  data() { return { working: false, actionError: null, copyMessage: '', actionKind: '', authRestored: false }; },
  mounted() {
    this._authRestored = event => {
      if ((event.detail?.service || 'jira') === this.failure?.service) this.authRestored = true;
    };
    window.addEventListener('auth-ok', this._authRestored);
    window.addEventListener('service-auth-ok', this._authRestored);
  },
  unmounted() {
    window.removeEventListener('auth-ok', this._authRestored);
    window.removeEventListener('service-auth-ok', this._authRestored);
  },
  computed: {
    failure() {
      const failure = requestFailure(this.actionError || this.error, this);
      if (!this.authRestored || !failure) return failure;
      if (!['auth', 'auth-pending'].includes(failure.kind)) return {...failure, needsLogin: false};
      return { ...failure, kind: 'auth-recovered', title: '로그인 연결을 복구했습니다', needsLogin: false,
        canRetry: this.operation === 'read', detail: this.operation === 'read'
          ? '이 내용만 다시 불러올 수 있습니다.' : '입력한 내용을 확인한 뒤 원래 제출 버튼으로 계속 진행해 주세요.' };
    },
    disabled() { return this.busy || this.working; },
    showRetry() { return !!(this.failure?.canRetry && typeof this.retry === 'function'); },
    showCheck() { return !!(this.check && (this.failure?.uncertain || this.failure?.kind === 'partial')); },
    technicalPreview() {
      const text = this.failure?.technical || '';
      return text.length > 4000 ? text.slice(0, 4000) + '\n… 전체 내용은 상세 정보 복사로 확인할 수 있습니다.' : text;
    },
    serviceLabel() { return { jira: 'Jira', confluence: 'Confluence', app: '앱' }[this.failure?.service] || '서비스'; },
    progressText() { return this.actionKind === 'check' ? '처리 결과를 확인하고 있습니다…' : '요청한 내용을 다시 불러오고 있습니다…'; },
  },
  watch: {
    error() { this.actionError = null; this.copyMessage = ''; this.authRestored = false; },
  },
  methods: {
    async runAction(callback, kind = 'retry') {
      if (this.disabled || typeof callback !== 'function') return;
      const original = this.error;
      this.working = true; this.actionKind = kind; this.actionError = null;
      try { await callback(); }
      catch (error) { if (this.error === original) this.actionError = error; }
      finally { this.working = false; this.actionKind = ''; }
    },
    requestLogin() {
      if (this.disabled || !this.failure?.needsLogin) return;
      // The application shell owns authentication. Only this explicit click asks it to act.
      window.dispatchEvent(new CustomEvent('request-service-login', { detail: { service: this.failure.service } }));
    },
    async copyDetails() {
      this.copyMessage = '';
      try {
        if (!globalThis.navigator?.clipboard?.writeText) throw new Error('Clipboard unavailable');
        await globalThis.navigator.clipboard.writeText(this.failure?.technical || '');
        this.copyMessage = '상세 정보를 복사했습니다.';
      } catch (_) { this.copyMessage = '복사하지 못했습니다. 아래 상세 정보를 선택해서 복사해 주세요.'; }
    },
  },
  template: `<section v-if="failure" class="request-notice" :data-kind="failure.kind"
      :role="disabled || failure.kind === 'auth-pending' ? 'status' : 'alert'" :aria-busy="disabled">
    <span class="request-notice-icon" aria-hidden="true">!</span>
    <div class="request-notice-body">
      <strong class="request-notice-title">{{ context ? context + ' · ' : '' }}{{ failure.title }}</strong>
      <p>{{ disabled ? progressText : failure.detail }}</p>
      <p v-if="cached" class="request-notice-cached">이전에 불러온 내용을 계속 표시하고 있습니다.</p>
      <div v-if="showRetry || showCheck || failure.needsLogin" class="request-notice-actions">
        <button v-if="showRetry" type="button" :disabled="disabled" @click="runAction(retry)">{{ retryLabel || '다시 불러오기' }}</button>
        <button v-if="showCheck" type="button" :disabled="disabled" @click="runAction(check, 'check')">처리 결과 확인</button>
        <button v-if="failure.needsLogin" type="button" :disabled="disabled" @click="requestLogin">{{ serviceLabel }} 로그인</button>
      </div>
      <details v-if="failure.technical" class="request-notice-details">
        <summary>상세 정보</summary>
        <button type="button" @click="copyDetails">상세 정보 복사</button>
        <span v-if="copyMessage" class="request-notice-copy" role="status">{{ copyMessage }}</span>
        <pre tabindex="0" aria-label="오류 상세 정보">{{ technicalPreview }}</pre>
      </details>
    </div>
  </section>`,
};
