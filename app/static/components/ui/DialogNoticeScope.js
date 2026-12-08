// Keep request state with its owner while presenting notices in the nearest dialog header.
export const DIALOG_NOTICE_HOST=Symbol('dialog-notice-host');

export default {
  name:'DialogNoticeScope',
  props:{inset:Boolean},
  data(){return {host:null};},
  provide(){return {[DIALOG_NOTICE_HOST]:()=>this.host};},
  mounted(){this.host=this.$refs.host;},
  template:`<div ref="host" class="dialog-notices" :class="{inset}"></div><slot />`,
};
