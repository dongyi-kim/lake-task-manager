// Description-only scaffolds. A restored draft or existing document always wins.
export const DESCRIPTION_FORMATS = [
  { key: 'common', label: '공통' }, { key: 'development', label: '개발업무' },
  { key: 'operations', label: '데이터운영' }, { key: 'voc', label: '단순 VOC' },
];
const fields = labels => '<ul>' + labels.map(label => '<li><p>' + label + ': </p></li>').join('') + '</ul>';
const WORK = {
  common: fields(['대상', '수행할 작업', '적용 범위·조건']),
  development: fields(['현재 동작 → 목표 동작', '변경 범위', '주요 제약·의존성']),
  operations: '<table><tbody><tr>' + ['작업 구분', '원천 → 대상', '범위·변경 내용', '완료 조건']
    .map(label => '<th><p>' + label + '</p></th>').join('') + '</tr><tr>'
    + '<td><p></p></td>'.repeat(4) + '</tr></tbody></table>',
  voc: fields(['질문·확인 요청', '대상 데이터', '조회 조건']),
};
export function descriptionTemplateHtml(kind = 'common') {
  return '<h2>배경·목적</h2><p></p><h2>작업 내용</h2>' + (WORK[kind] || WORK.common)
    + '<h2>완료 조건</h2><ul data-type="taskList"><li data-type="taskItem" data-checked="false"><p></p></li></ul>'
    + '<h2>참고 자료</h2><p></p>';
}
export const descriptionTemplateMethods = {
  isDescriptionTemplate() {
    return this.kind === 'description' && !!this._descriptionScaffolds?.has(this._ed?.getHTML());
  },
  initializeDescriptionTemplate() {
    if (!this.restored && !this.draftConflict && !this.draftError && this._ed?.isEmpty) {
      this.applyDescriptionTemplate('common', true);
    }
  },
  applyDescriptionTemplate(kind, automatic = false) {
    const ed = this._ed;
    if (this.kind !== 'description' || !ed || this.readOnly || this.busy || this.aiBusy
        || this.draftConflict || this.mutationPending || this.submitMutationId) return;
    const replace = ed.isEmpty || this.isDescriptionTemplate();
    const html = descriptionTemplateHtml(kind);
    this.descriptionFormat = '';
    if (replace) {
      ed.chain().setMeta('addToHistory', !automatic).setContent(html, { emitUpdate: false }).run();
      (this._descriptionScaffolds ||= new Set()).add(ed.getHTML());
    } else if (!automatic) {
      // Never replace an active selection or existing text when choosing another format.
      ed.chain().insertContentAt(ed.state.doc.content.size, html).focus('end').run();
    }
    this.tick++;
  },
};
