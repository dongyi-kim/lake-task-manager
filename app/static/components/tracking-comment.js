import { eventText } from './trackingModel.js';

// bodyHtml is produced by the server's shared Jira renderer and sanitizer.
let nextCommentId = 0;
const MAX_BODY_BYTES = 64 * 1024;
const PREVIEW_CHARS = 4096;

function exceedsBodyBudget(value) {
  if (typeof value !== 'string') return false;
  if (value.length > MAX_BODY_BYTES) return true;
  let bytes = 0;
  // Stop counting at the limit; TextEncoder would allocate the entire huge body.
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i);
    if (code < 0x80) bytes++;
    else if (code < 0x800) bytes += 2;
    else if (code >= 0xd800 && code <= 0xdbff && i + 1 < value.length &&
             value.charCodeAt(i + 1) >= 0xdc00 && value.charCodeAt(i + 1) <= 0xdfff) {
      bytes += 4; i++;
    } else bytes += 3;
    if (bytes > MAX_BODY_BYTES) return true;
  }
  return false;
}

export function commentPresentation(event) {
  const limited = !!event.bodyPreview || [event.body, event.bodyHtml, event.bodyText].some(exceedsBodyBudget);
  const text = eventText(event);
  // A plain-text prefix is safe at any boundary; never slice trusted HTML markup.
  return {limited, html: limited ? '' : event.bodyHtml || '', text: limited ? text.slice(0, PREVIEW_CHARS) : text};
}

export function commentLineLayout(rects, top, lineHeight) {
  const lines = [];
  for (const rect of [...rects].sort((a, b) => a.top - b.top)) {
    const previous = lines.at(-1);
    if (previous && Math.abs(previous.top - rect.top) < lineHeight * .45) {
      previous.bottom = Math.max(previous.bottom, rect.bottom);
    } else lines.push({top: rect.top, bottom: rect.bottom});
  }
  return {foldable: lines.length >= 3,
    previewHeight: Math.max(lineHeight * 2, (lines[1]?.bottom ?? top) - top)};
}

export default {
  name: 'TrackingComment',
  props: {event: {type: Object, required: true}, ticketButton: Boolean},
  emits: ['ticket'],
  data() {
    return {expanded: false, foldable: false, previewHeight: 42,
      bodyId: `tr-comment-${++nextCommentId}`};
  },
  computed: {
    presentation() { return commentPresentation(this.event); },
    bodyHtml() { return this.presentation.html; },
    bodyText() { return this.presentation.text; },
    limited() { return this.presentation.limited; },
  },
  watch: {
    expanded() { this.$nextTick(() => this.updateFocusability()); },
    event: {handler() {
      this.expanded = false;
      this.foldable = false;
      this.$nextTick(() => this.measure());
    }},
  },
  mounted() {
    this._resizeObserver = new ResizeObserver(() => this.measure());
    this._resizeObserver.observe(this.$refs.body);
    this.$refs.body.addEventListener('load', this.measure, true);
    this.measure();
  },
  beforeUnmount() {
    this._resizeObserver?.disconnect();
    this.$refs.body?.removeEventListener('load', this.measure, true);
  },
  methods: {
    measure() {
      const body = this.$refs.body;
      if (!body || !body.getBoundingClientRect().width) return;
      const lineHeight = parseFloat(getComputedStyle(body).lineHeight) || 21;
      const rects = [];
      const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
      const range = document.createRange();
      let visited = 0;
      // Only the first three lines determine the fold. Bound both node walking
      // and Range layout, even for a single enormous text node in an old run.
      while (visited++ < 64 && rects.length < 32 && walker.nextNode()) {
        const node = walker.currentNode;
        const end = Math.min(node.textContent.length, 256);
        if (!node.textContent.slice(0, end).trim()) continue;
        range.setStart(node, 0);
        range.setEnd(node, end);
        const fragments = range.getClientRects();
        for (let i = 0; i < fragments.length && rects.length < 32; i++) {
          const rect = fragments[i];
          if (rect.width && rect.height) rects.push(rect);
        }
        if (commentLineLayout(rects, 0, lineHeight).foldable) break;
      }
      // Preserve blank lines and large non-text content such as attached images.
      const elements = document.createTreeWalker(body, NodeFilter.SHOW_ELEMENT);
      visited = 0;
      while (visited++ < 64 && rects.length < 32 && elements.nextNode()) {
        const node = elements.currentNode;
        if (node.tagName !== 'BR' && node.tagName !== 'IMG') continue;
        const rect = node.getBoundingClientRect();
        rects.push({top: rect.top, bottom: rect.bottom});
        if (node.tagName === 'IMG' && rect.height >= lineHeight * 3) {
          rects.push({top: rect.top + lineHeight, bottom: rect.top + lineHeight * 2},
            {top: rect.top + lineHeight * 2, bottom: rect.top + lineHeight * 3});
        }
      }
      const layout = commentLineLayout(rects, body.getBoundingClientRect().top, lineHeight);
      this.foldable = layout.foldable;
      this.previewHeight = Math.ceil(layout.previewHeight);
      this.$nextTick(() => this.updateFocusability());
    },
    updateFocusability() {
      const body = this.$refs.body;
      if (!body) return;
      if (!this._originalTabindex) this._originalTabindex = new WeakMap();
      const boundary = body.parentElement.getBoundingClientRect().bottom;
      for (const target of body.querySelectorAll('a[href], button, input, [tabindex]')) {
        if (!this._originalTabindex.has(target)) this._originalTabindex.set(target, target.getAttribute('tabindex'));
        if (this.foldable && !this.expanded && target.getBoundingClientRect().bottom > boundary + 1) {
          target.setAttribute('tabindex', '-1');
        } else {
          const original = this._originalTabindex.get(target);
          if (original === null) target.removeAttribute('tabindex');
          else target.setAttribute('tabindex', original);
        }
        // Tracking is a saved observation; checkboxes do not mutate Jira.
        if (target.matches('input')) target.disabled = true;
      }
    },
  },
  template: `
    <div class="tr-comment" :class="{'is-collapsed': foldable && !expanded}">
      <div :id="bodyId" class="tr-comment-clip"
        :style="foldable && !expanded ? {maxHeight: previewHeight + 'px'} : null">
        <div v-if="bodyHtml" ref="body" class="tr-comment-body tkt-desc" v-html="bodyHtml"></div>
        <div v-else ref="body" class="tr-comment-body tr-comment-plain">{{ bodyText }}</div>
      </div>
      <p v-if="limited" class="tr-muted">긴 댓글의 일부만 표시합니다. 전체 내용은 원본 티켓에서 확인할 수 있습니다.
        <button v-if="ticketButton && event.issueKey" type="button" class="tr-comment-toggle" @click="$emit('ticket',event.issueKey)">원본 티켓에서 전체 댓글 보기</button>
      </p>
      <button v-if="foldable && !limited" type="button" class="tr-comment-toggle"
        :aria-expanded="expanded" :aria-controls="bodyId" @click="expanded = !expanded">
        {{ expanded ? '댓글 접기' : '댓글 펼치기' }}
        <span aria-hidden="true">{{ expanded ? '−' : '+' }}</span>
      </button>
    </div>`,
};
