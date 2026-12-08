import { api, commentBodyPath } from '../../lib/api.js';
import { commentVersionAt } from '../../lib/ticketUpdates.js';
import RequestNotice from './RequestNotice.js';
import { userFacingFailure } from '../../lib/requestFailure.js';

// Large bodies are read inside LTM. Viewport rendering and the shared bounded
// cache keep offscreen discussions from retaining unlimited DOM or body copies.
export default {
  name: 'CommentBody',
  components: {RequestNotice},
  props: { ticketKey: String, comment: Object, alreadyRead: Boolean, readThrough: Number },
  emits: ['loaded', 'content-click'],
  data() { return { html: this.comment.bodyTooLarge ? null : this.comment.html || '',
    loading: false, error: '', height: 0, visible: false, tooLong: false, expanded: false,
    resolvedVersion: 0, receipt: null }; },
  computed: {
    foldable() { return this.alreadyRead && this.tooLong && (!this.comment.bodyTooLarge
      || (this.resolvedVersion > 0 && this.resolvedVersion <= this.readThrough)); },
    bodyId() { return 'comment-body-' + this.ticketKey + '-' + this.comment.id; },
  },
  mounted() {
    this._cacheUpdate = event => {
      const detail = event.detail;
      if (!this.comment.bodyTooLarge || !this.visible || detail?.path !== commentBodyPath(this.ticketKey, this.comment)) return;
      if (detail.removed) { this.html = null; this.error = userFacingFailure(null, '댓글 본문을 다시 확인해 주세요.', {service:'jira'}); }
      else if (String(detail.value?.id) === String(this.comment.id) && typeof detail.value?.html === 'string'
          && detail.value.complete !== false) {
        this.adopt(detail.value);
      }
    };
    window.addEventListener('api-cache-updated', this._cacheUpdate);
    this.observe();
    this.contentReady();
  },
  unmounted() {
    this._observer?.disconnect(); this._resize?.disconnect(); this._request?.abort(); clearTimeout(this._retry);
    window.removeEventListener('api-cache-updated', this._cacheUpdate);
  },
  watch: {
    comment(next, previous) {
      this.reset(next.id === previous.id && (next.updated || next.date) === (previous.updated || previous.date));
    },
    ticketKey() { this.reset(); },
  },
  methods: {
    reset(preserveExpanded = false) {
      this._request?.abort(); this._request = null;
      clearTimeout(this._retry);
      this.html = this.comment.bodyTooLarge ? null : this.comment.html || '';
      this.loading = false; this.error = ''; this.height = 0; this.tooLong = false;
      this.receipt = null; this.resolvedVersion = 0;
      if (!preserveExpanded) this.expanded = false;
      this._observer?.disconnect(); this._resize?.disconnect();
      this.$nextTick(() => { this.observe(); this.contentReady(); });
    },
    contentReady() {
      this.$nextTick(() => {
        const content = this.$refs.content;
        this._resize?.disconnect();
        if (!content) return;
        const measure = () => { this.tooLong = content.scrollHeight > 320; };
        measure();
        if (window.ResizeObserver) { this._resize = new ResizeObserver(measure); this._resize.observe(content); }
        this.$emit('loaded', this.receipt);
      });
    },
    adopt(row) {
      this.error = '';
      this.resolvedVersion = commentVersionAt(row);
      this.receipt = { id: String(row.id), version: this.resolvedVersion,
        fetchedAt: row.fetchedAt, complete: row.complete !== false };
      this.html = row.html; this.height = 0;
      this.contentReady();
    },
    observe() {
      if (!this.comment.bodyTooLarge) { this.visible = true; return; }
      if (!window.IntersectionObserver) { this.visible = true; this.load(); return; }
      this._observer = new IntersectionObserver(entries => {
        this.visible = entries[0].isIntersecting;
        if (this.visible) this.load();
        else {
          this.height = this.$el.getBoundingClientRect().height;
          this._request?.abort(); this._request = null;
          clearTimeout(this._retry);
          this.loading = false; this.html = null;
          this._resize?.disconnect();
        }
      }, { rootMargin: '300px' });
      this._observer.observe(this.$el);
    },
    async load() {
      if (this.loading || this.html !== null) return;
      clearTimeout(this._retry);
      const controller = this._request = new AbortController();
      const key = this.ticketKey, comment = this.comment;
      this.loading = true; this.error = '';
      try {
        const row = await api.commentBody(key, comment, controller.signal);
        if (controller.signal.aborted || this._request !== controller) return;
        if (!row || String(row.id) !== String(comment.id) || typeof row.html !== 'string' || row.bodyTooLarge) {
          throw new Error('댓글 본문을 확인할 수 없습니다.');
        }
        if (row.complete === false) {
          const error = new Error('댓글이 변경되어 다시 확인하고 있습니다.'); error.retryable = true; throw error;
        }
        this.adopt(row);
      } catch (error) {
        if (!controller.signal.aborted && this._request === controller) {
          this.error = error;
          if (error.retryable || !error.status || error.status >= 500) {
            this._retry = setTimeout(() => { if (this.visible) this.load(); }, 5000);
          }
        }
      } finally { if (this._request === controller) this.loading = false; }
    },
  },
  template: `<div class="tkt-cmt-b tkt-desc" :style="height ? {minHeight: height + 'px'} : null"
                 @click="$emit('content-click', $event)">
    <RequestNotice v-if="error" :error="error" service="jira" context="댓글 본문" :retry="load" :busy="loading" />
    <div v-else-if="html === null" class="muted" role="status">댓글 불러오는 중…</div>
    <template v-else>
      <div ref="content" :id="bodyId" class="cmt-body-html" :class="{folded: foldable && !expanded}" v-html="html"></div>
      <button v-if="foldable" type="button" class="tkt-cmt-act cmt-fold" :aria-expanded="expanded"
              :aria-controls="bodyId" @click.stop="expanded = !expanded">{{ expanded ? '접기' : '더보기' }}</button>
    </template>
  </div>`,
};
