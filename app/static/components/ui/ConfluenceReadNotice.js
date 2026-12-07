import RequestNotice from './RequestNotice.js';

export default {
  props: { error: [Object,String], loading: Boolean, slow: Boolean, retrying: Boolean, cached: Boolean, url: String },
  components: { RequestNotice },
  emits: ['retry'],
  template: `<section v-if="loading && (slow || retrying) || error" class="conf-read-notice" :class="{'is-error': !!error && !loading}"
    :role="loading ? 'status' : undefined" :aria-live="loading ? 'polite' : undefined">
    <template v-if="loading"><span class="conf-notice-icon" aria-hidden="true">↻</span>
    <div class="conf-notice-content"><strong>{{ retrying ? '문서를 다시 불러오는 중…' : 'Confluence 응답을 기다리고 있습니다' }}</strong>
      <p>다른 문서를 탐색하거나 다른 화면으로 이동할 수 있습니다.</p>
      <p v-if="cached">이전에 불러온 내용을 표시하고 있습니다.</p>
    </div></template>
    <div v-else class="conf-notice-content">
      <RequestNotice :error="error" service="confluence" context="문서" :retry="error?.status === 404 ? undefined : () => $emit('retry')" retry-label="문서 다시 불러오기" :cached="cached" />
      <div v-if="url" class="conf-notice-actions"><a class="btn" :href="url" target="_blank" rel="noopener noreferrer">Confluence에서 열기</a></div>
    </div>
  </section>`,
};
