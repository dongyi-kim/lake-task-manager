import { requestFailure } from '../../lib/requestFailure.js';
import RequestFailureDetails from './RequestFailureDetails.js';
import { DIALOG_NOTICE_HOST } from './DialogNoticeScope.js';

export default {
  name: 'RequestNotice',
  inheritAttrs: false,
  inject: {resolveNoticeHost:{from:DIALOG_NOTICE_HOST,default:null}},
  components: {RequestFailureDetails},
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
  data() { return { working: false, actionError: null, detailsSnapshot: null, actionKind: '', authRestored: false }; },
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
    noticeHost() { return this.resolveNoticeHost?.() || null; },
    failure() {
      const failure = requestFailure(this.actionError || this.error, this);
      if (!this.authRestored || !failure) return failure;
      if (!['auth', 'auth-pending'].includes(failure.kind)) return {...failure, needsLogin: false};
      return { ...failure, kind: 'auth-recovered', title: '로그인 연결을 복구했습니다', needsLogin: false,
        summary: '연결 복구됨',
        canRetry: this.operation === 'read', detail: this.operation === 'read'
          ? '이 내용만 다시 불러올 수 있습니다.' : '입력한 내용을 확인한 뒤 원래 제출 버튼으로 계속 진행해 주세요.' };
    },
    disabled() { return this.busy || this.working; },
    showRetry() { return !!(this.failure?.canRetry && typeof this.retry === 'function'); },
    showCheck() { return !!(this.check && (this.failure?.uncertain || this.failure?.kind === 'partial')); },
    serviceLabel() { return { jira: 'Jira', confluence: 'Confluence', bitbucket: 'Bitbucket', ai: 'AI 서비스', app: '앱' }[this.failure?.service] || '서비스'; },
    progressText() { return this.actionKind === 'check' ? '처리 결과 확인 중…' : '다시 불러오는 중…'; },
  },
  watch: {
    error(value) {
      this.actionError = null; this.authRestored = false;
      if (value == null || value === '') this.detailsSnapshot = null;
    },
    context() { this.detailsSnapshot = null; },
    service() { this.detailsSnapshot = null; },
  },
  methods: {
    openDetails() { this.detailsSnapshot = {failure:this.failure,context:this.context,cached:this.cached}; },
    async runAction(callback, kind = 'retry') {
      if (this.disabled || typeof callback !== 'function') return;
      const original = this.error;
      this.working = true; this.actionKind = kind; this.actionError = null;
      try { await callback(); }
      catch (error) { if (this.error === original) this.actionError = error; }
      finally { this.working = false; this.actionKind = ''; }
    },
    requestLogin() {
      if (!this.failure?.needsLogin) return;
      // The application shell owns authentication. Only this explicit click asks it to act.
      window.dispatchEvent(new CustomEvent('request-service-login', { detail: { service: this.failure.service } }));
    },
  },
  template: `<Teleport :to="noticeHost || 'body'" :disabled="!noticeHost"><section v-if="failure" class="request-notice" :data-kind="failure.kind" v-bind="$attrs"
      :class="{'is-pending': working || ['auth-pending','auth-recovered'].includes(failure.kind)}"
      :role="disabled || failure.kind === 'auth-pending' ? 'status' : 'alert'" :aria-busy="disabled">
    <span class="request-notice-title" :title="(context ? context + ' · ' : '') + (working ? progressText : failure.summary)">{{ context ? context + ' · ' : '' }}{{ working ? progressText : failure.summary }}</span>
      <div class="request-notice-actions">
        <button v-if="showRetry" type="button" :disabled="disabled" @click="runAction(retry)">{{ retryLabel || '다시 불러오기' }}</button>
        <button v-if="showCheck" type="button" :disabled="disabled" @click="runAction(check, 'check')">처리 결과 확인</button>
        <button v-if="failure.needsLogin" type="button" @click="requestLogin">{{ serviceLabel }} 로그인</button>
        <button type="button" @click="openDetails">상세 보기</button>
      </div>
    <RequestFailureDetails v-if="detailsSnapshot" :failure="detailsSnapshot.failure" :context="detailsSnapshot.context" :cached="detailsSnapshot.cached" @close="detailsSnapshot = null" />
  </section></Teleport>`,
};
