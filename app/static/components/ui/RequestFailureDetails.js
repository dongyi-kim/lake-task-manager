export default {
  name: 'RequestFailureDetails',
  props: { failure: Object, context: String, cached: Boolean },
  emits: ['close'],
  data() { return {copyMessage:''}; },
  mounted() {
    // Keyboard input belongs to this modal, including Enter/arrows used by the
    // underlying search overlay. Native button, focus and scroll defaults still run.
    window.addEventListener('keydown',this._dialogKeys=event=>{
      if (this.$refs.dialog.contains(event.target)) event.stopPropagation();
    },true);
    this.$refs.dialog.showModal();
  },
  beforeUnmount() {
    window.removeEventListener('keydown',this._dialogKeys,true);
    this.$refs.dialog?.close();
  },
  computed: {
    technicalPreview() {
      const text=this.failure?.technical || '';
      return text.length > 4000 ? text.slice(0,4000)+'\n… 전체 내용은 상세 정보 복사로 확인할 수 있습니다.' : text;
    },
  },
  methods: {
    close() { this.$emit('close'); },
    backdropClick(event) {
      if (event.target!==this.$refs.dialog) return;
      const rect=this.$refs.dialog.getBoundingClientRect();
      if (event.clientX<rect.left || event.clientX>rect.right || event.clientY<rect.top || event.clientY>rect.bottom) this.close();
    },
    async copyDetails() {
      this.copyMessage='';
      try {
        if (!globalThis.navigator?.clipboard?.writeText) throw new Error('Clipboard unavailable');
        await navigator.clipboard.writeText(this.failure?.technical || '');
        this.copyMessage='상세 정보를 복사했습니다.';
      } catch (_) { this.copyMessage='복사하지 못했습니다. 아래 내용을 선택해서 복사해 주세요.'; }
    },
  },
  template: `<Teleport to="body"><dialog ref="dialog" class="request-failure-dialog" aria-label="오류 상세"
      @cancel.prevent.stop="close" @keydown.esc.stop @click.stop="backdropClick">
    <header><h3>{{ context ? context + ' · ' : '' }}{{ failure.title }}</h3>
      <button type="button" autofocus @click="close" aria-label="닫기">닫기</button></header>
    <p>{{ failure.detail }}</p>
    <p v-if="cached" class="request-notice-cached">이전에 불러온 내용을 계속 표시하고 있습니다.</p>
    <template v-if="failure.technical">
      <div class="request-failure-copy"><button type="button" @click="copyDetails">상세 정보 복사</button>
        <span v-if="copyMessage" role="status">{{ copyMessage }}</span></div>
      <pre tabindex="0" aria-label="오류 상세 정보">{{ technicalPreview }}</pre>
    </template>
  </dialog></Teleport>`,
};
