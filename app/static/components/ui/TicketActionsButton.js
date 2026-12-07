import TicketActionDialog from './TicketActionDialog.js';

export default {
  name: 'TicketActionsButton',
  components: { TicketActionDialog },
  props: { ticketKey: String, summary: String },
  data: () => ({ open: false, action: '' }),
  mounted() {
    this._outside = event => { if (!this.$el.contains(event.target)) this.open = false; };
    document.addEventListener('pointerdown', this._outside);
  },
  unmounted() { document.removeEventListener('pointerdown', this._outside); },
  methods: {
    select(action) { this.open = false; this.action = action; },
    closeAction() { this.action = ''; this.$nextTick(() => this.$refs.trigger?.focus()); },
  },
  template: `<div class="ticket-actions-button" @keydown.esc.stop="open = false">
    <button ref="trigger" type="button" class="tb-btn" aria-label="티켓 작업" aria-haspopup="menu" :aria-expanded="open" @click="open = !open">작업 ⋯</button>
    <div v-if="open" class="ticket-actions-menu" role="menu">
      <button type="button" role="menuitem" class="tkm-i" @click="select('clone')">티켓 복제</button>
      <button type="button" role="menuitem" class="tkm-i danger" @click="select('delete')">티켓 삭제</button>
    </div>
    <TicketActionDialog v-if="action" :key="action + ticketKey" :ticket-key="ticketKey" :summary="summary" :action="action" @close="closeAction" />
  </div>`,
};
