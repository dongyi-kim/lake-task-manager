// Reference dashboard chrome. Collection remains in TrackingView; local exploration
// is delegated to the briefing, navigation, and evidence components.
export default `
<section class="tracking-reference" aria-label="Tracking" @keydown.esc="picker = ''">
  <form class="rf-query" aria-label="조회 조건과 보고 도구" @submit.prevent="collect">
    <fieldset><legend class="rf-sr">조회 기간 · 한국 시간, 양끝 날짜 포함</legend><label for="tracking-start">기간</label>
      <input id="tracking-start" type="date" v-model="startDate" :max="endDate || today" aria-label="시작일" required><span class="rf-muted">—</span><input type="date" v-model="endDate" :min="startDate" :max="today" aria-label="종료일" required>
      <div class="rf-presets"><button type="button" @click="preset('today')">오늘</button><button type="button" @click="preset('week')">최근 7일</button><button type="button" @click="preset('lastWeek')">지난주</button><button type="button" @click="preset('month')">30일</button></div>
    </fieldset>
    <div class="rf-picker" v-for="kind in ['modules','people']" :key="kind"><span>{{ kind === 'modules' ? '모듈' : '사람' }}</span>
      <button type="button" class="rf-picker-button" @click="togglePicker(kind)" :aria-expanded="picker === kind" :aria-controls="'tracking-picker-'+kind" :disabled="!optionsLoaded" :title="kind === 'people' ? '기간 중 담당 업무와 본인 활동을 수집합니다' : '여러 모듈을 함께 선택할 수 있습니다'">{{ selectionLabel(kind) }}<span aria-hidden="true">⌄</span></button>
      <div v-if="picker === kind" class="rf-picker-menu" :id="'tracking-picker-'+kind"><input type="search" v-model="pickerQuery" :aria-label="kind === 'people' ? '사람 찾기' : '모듈 찾기'" placeholder="이름으로 찾기"><button type="button" class="rf-text-button" @click="selectAll(kind)">선택 해제 · 전체 조회</button>
        <div class="rf-picker-list"><label v-for="option in pickerOptions" :key="option.id"><input type="checkbox" :checked="isSelected(kind,option.id)" @change="toggleValue(kind,option.id)"><span>{{ option.name }}</span></label><p v-if="!pickerOptions.length">일치하는 대상이 없습니다.</p></div><button type="button" class="rf-primary" @click="picker = ''">선택 완료</button>
      </div>
    </div>
    <button type="submit" class="rf-primary" :disabled="!!validation || pending || !optionsLoaded">{{ pending ? '요청 중…' : progressView.active ? '새 조회 추가' : '조회' }}</button>
    <div class="rf-query-actions" role="group" aria-label="저장 결과와 보고서">
      <button type="button" @click="showOverlay('history')" :disabled="!recent.length">이전 조회</button>
      <button type="button" @click="showOverlay('ai')" :disabled="!run">AI 요약</button>
      <button type="button" @click="showOverlay('copy')" :disabled="!run">보고서 복사</button>
    </div>
  </form>
  <div v-if="picker" class="rf-picker-backdrop" @click="picker = ''"></div>
  <p v-if="validation" class="rf-alert" role="alert">{{ validation }}</p>
  <RequestNotice :error="optionsError" service="jira" context="조회 대상" :retry="initialize" :busy="pending" :cached="optionsLoaded" />
  <RequestNotice :error="error" service="jira" context="기간 활동 조회" :operation="errorOperation"
                 :retry="errorOperation === 'read' ? errorRetry : undefined" :check="errorOperation === 'write' ? initialize : undefined"
                 :busy="pending || resultPending" :cached="!!run" />
  <section v-if="collectionRun" class="rf-collection" aria-label="수집 진행 상태" :class="{'is-paused':canResume,'is-active':progressView.active}">
    <div class="rf-collection-line">
      <span class="rf-collection-stage" role="status"><strong>{{ progressView.label }}</strong><span v-if="progressView.count">{{ progressView.count }}</span></span>
      <span class="rf-collection-period">{{ dateLabel(collectionRun.request?.startDate) }} — {{ dateLabel(collectionRun.request?.endDate) }}</span>
      <span v-if="progressView.active">경과 {{ progressView.elapsed }}</span><span v-if="progressView.active && progressView.restRequests !== null">REST {{ progressView.restRequests }}회</span>
      <span v-if="progressView.active && progressView.currentIssue" class="rf-collection-ticket">{{ progressView.currentIssue }}</span>
      <div class="rf-collection-actions">
        <button v-if="canResume" @click="runAction('resume')" :disabled="pending">{{ actionPending === 'resume' ? '재개 요청 중…' : '이어서 수집' }}</button><button v-if="progressView.active" @click="runAction('cancel')" :disabled="pending">{{ actionPending === 'cancel' ? '취소 요청 중…' : '수집 취소' }}</button>
        <button v-if="!progressView.active || collectionRun.resultRevision" @click="loadResult()" :disabled="pending || resultPending">{{ resultPending ? '결과 여는 중…' : progressView.active ? '확보한 결과 열기' : '저장 결과 열기' }}</button>
      </div>
    </div>
    <progress v-if="progressView.active" class="rf-collection-progress" :value="progressView.determinate ? progressView.processed : undefined" :max="progressView.total || 1" :aria-label="progressView.label+' · '+(progressView.count || '전체 수 확인 중')"></progress>
    <p v-if="progressView.message" class="rf-collection-note">{{ progressView.message }}</p>
    <details v-if="collectionError" class="rf-collection-note"><summary>최근 수집 오류 상세</summary><pre>{{ collectionError }}</pre></details>
  </section>
  <div v-if="pollError"><RequestNotice :error="pollError" service="jira" context="수집 상태" :retry="refreshCollection" retry-label="지금 확인" :busy="pending" :cached="!!collectionRun" />
    <p class="rf-collection-note">상태 연결을 자동으로 다시 확인합니다. 서버 수집 요청은 유지됩니다.</p></div>
  <template v-if="run">
    <div class="rf-run-status" :class="{'is-partial':provisional}"><span class="rf-status-dot"></span><strong>{{ previousResult ? '화면: 이전 조회 결과' : '화면: 저장 결과' }}</strong><span>{{ dateLabel(run.request?.startDate) }} — {{ dateLabel(run.request?.endDate) }}</span><span>{{ observationLabel }}</span>
      <span v-if="provisional">확인된 활동만 표시 · 잠정 집계</span><span v-if="changedRequest" class="rf-draft">조건 변경됨 · 조회 시 적용</span>
      <button class="rf-audit-button" @click="showOverlay('audit')">이 결과의 수집 범위와 비용</button>
    </div>
    <div class="rf-workspace" :class="{'has-detail':reportEvidenceOpen,'is-leaf':reportEvidenceOpen && summaryDisabled}" :style="{'--tracking-nav-width':hierarchyWidth+'px'}">
      <TrackingReferenceNav id="tracking-hierarchy" :rows="navigationRows" :all-rows="allRows" :active-id="reportEvidenceOpen && summaryDisabled ? selectedId : scopeId" :detail-id="reportEvidenceOpen ? selectedId : ''" :closed="scopeClosed" :pins="pins" :width="hierarchyWidth" :collapsed="treeCollapsed" :reveal-matches="matchedOnly && !!(query || highlight)" :total="rootWorkCount" :scope-label="scopeLabel" @scope="selectScope" @fold="foldScope" @collapse="setTreeCollapsed" @pin="togglePin" @inspect="inspectReference" />
      <TrackingSplitter v-if="!treeCollapsed" :width="hierarchyWidth" :default-width="referenceNavWidth" :minimum-width="220" :maximum-width="440" @resize="hierarchyWidth = $event" />
      <main class="rf-main" v-show="!(reportEvidenceOpen && summaryDisabled)">
        <TrackingBriefing ref="briefing" :key="run.id" :run="displayRun" :scope-id="scopeId" :query="query" :highlight="highlight" :matched-only="matchedOnly" :pins="pins" :evidence-open="reportEvidenceOpen" @scope="selectScope" @inspect="inspectReference" @evidence="focusEvidence" @ticket="openTicket" @query="query = $event" @highlight="setHighlight" @matched-only="matchedOnly = $event" @pin="togglePin" />
      </main>
      <TrackingReferenceDetail ref="referenceDetail" v-if="reportEvidenceOpen" :row="selected" :run="displayRun" :events="allSelectedEvents" :match-keys="[...matchKeys]" :has-match="!!(query || highlight)" :selected-event-id="selectedEventId" :leaf="summaryDisabled" @close="closeReferenceDetail" @scope="selectScope" @ticket="openTicket" @focus="focusEvidence" />
    </div>
  </template>
  <div v-else class="rf-start"><TrackingReferenceIcon name="layers" :size="30" /><h2>{{ pending || resultPending ? '조회 결과를 여는 중…' : progressView.active ? '기간의 활동을 수집하고 있습니다' : collectionRun ? '확보한 결과를 열 수 있습니다' : '기간의 변화를 한눈에' }}</h2><p>{{ progressView.active ? '수집을 마치면 결과를 표시합니다. 다른 화면을 사용해도 수집은 계속됩니다.' : '기간과 대상을 선택하면 완료된 업무, 변경 사항과 댓글을 업무 계층으로 정리합니다.' }}</p><p class="rf-muted">검색·강조·보기 전환은 저장된 결과에서 동작합니다.</p></div>
  <dialog ref="overlayDialog" class="rf-dialog" aria-labelledby="tracking-dialog-title" @close="overlayClosed" @click="dialogBackdrop">
    <header><div><small>{{ overlay === 'ai' ? '전체 조회 범위' : 'TRACKING' }}</small><h2 id="tracking-dialog-title">{{ overlayTitle }}</h2></div><button class="rf-dialog-close" @click="closeOverlay" aria-label="닫기">×</button></header>
    <div class="rf-dialog-body">
      <div v-if="overlay === 'history'" class="rf-history"><p class="rf-muted">저장된 결과를 엽니다. 다시 수집하지 않습니다.</p><button v-for="item in recent" :key="item.id" @click="openPrevious(item.id)" :disabled="pending"><span><strong>{{ dateLabel(item.request?.startDate) }} — {{ dateLabel(item.request?.endDate) }}</strong><small>{{ item.request?.modules?.length || '전체' }} 모듈 · {{ item.request?.people?.length || '전체' }} 사람</small></span><span>{{ statusLabel(item.status) }}</span></button></div>
      <div v-if="overlay === 'copy'"><p class="rf-muted">{{ reportEvidenceOpen && summaryDisabled ? "현재 티켓의 조회 기간 내 활동입니다." : "현재 보고 범위와 필터가 반영된 내용입니다." }}</p><textarea ref="reportText" class="rf-copy-text" v-model="reportCopyText" aria-label="보고서 내용"></textarea><div class="rf-dialog-actions"><span role="status">{{ copyState }}</span><button class="rf-primary" @click="copyReport">클립보드에 복사</button></div></div>
      <div v-if="overlay === 'ai'" class="rf-ai"><p class="rf-muted">{{ dateLabel(run?.request?.startDate) }} — {{ dateLabel(run?.request?.endDate) }} · 선택 계층과 관계없이 전체 조회 결과를 요약합니다.</p><p v-if="provisional" class="rf-warning">일부 수집 근거에 따른 잠정 요약</p><RequestNotice v-if="!options.aiEnabled" :error="{message:options.aiReason,publicMessage:'AI 연결 설정을 확인해 주세요.'}" service="ai" context="AI 요약 설정" /><button class="rf-primary" @click="summarize" :disabled="!options.aiEnabled || aiPending || busy">{{ aiPending ? '근거를 읽는 중…' : ai ? 'AI 요약 다시 생성' : 'AI 요약 생성' }}</button><RequestNotice :error="aiError" service="ai" context="AI 요약" operation="write" :busy="aiPending" /><ul v-if="ai"><li v-for="(item,i) in ai.items || []" :key="i">{{ item.text }}<div><button v-for="id in item.evidenceIds || []" :key="id" class="rf-text-button" @click="openAiEvidence(id)">{{ evidenceLabel(id) }} · 근거</button></div></li></ul><p v-if="ai" class="rf-muted">추가 Jira 조회 없음 · 사용 토큰 {{ ai.usage?.totalTokens ?? '미확인' }}</p></div>
      <div v-if="overlay === 'audit'" class="rf-audit"><p>시작일·종료일 포함 · 한국 시간 · 기간 중 담당 업무와 본인 활동 · 조직과 WBS는 현재 설정 기준</p><p>생성·완료는 고유 티켓 수. 재오픈·재완료 사건은 상세 근거에 표시. 삭제된 댓글과 과거 편집본은 복원하지 않습니다.</p><p class="rf-muted">수집 단계는 조회 당시 기록입니다. 처리 완료여도 댓글·변경 이력이 일부 미확인일 수 있습니다. 화면 분류는 현재 VOC 설정, 탐색은 검색·강조 조건, 기간 활동은 선택한 보고 범위 기준입니다. 업무 요약의 활동 분류·현재 상태 필터 적용 전 수치입니다.</p>
        <dl aria-label="수집 단계별 티켓 수"><template v-for="stage in collectionAudit.stages" :key="stage.id"><dt>{{ stage.label }}</dt><dd :data-collection-stage="stage.id"><template v-if="collectionAudit.recorded">전체 {{ stage.total ?? '미확인' }} · VOC {{ stage.voc ?? '미확인' }} · {{ stage.state }}</template><template v-else>미기록</template></dd></template></dl>
        <p class="rf-muted">수집 당시 VOC: {{ collectionAudit.frozenVocComponent || '미기록' }}<template v-if="collectionAudit.vocComponentChanged"> · 현재 분류 설정: {{ collectionAudit.currentVocComponent }}</template></p>
        <dl aria-label="현재 화면의 티켓과 기간 활동"><dt>화면 분류</dt><dd data-collection-local="display">전체 {{ collectionAudit.display.total }} · VOC {{ collectionAudit.display.voc }}</dd><dt>탐색 티켓</dt><dd data-collection-local="navigation">전체 {{ collectionAudit.navigation.total }} · VOC {{ collectionAudit.navigation.voc }}</dd><dt>보고 범위의 기간 활동</dt><dd data-collection-local="activity">활동 티켓 {{ collectionAudit.activity.issues }} · 이벤트 {{ collectionAudit.activity.events }}</dd></dl>
        <p class="rf-muted">{{ collectionFilterLabel }}</p><p class="rf-muted">티켓 수는 중복 경로와 문맥용 상위 항목을 제외합니다. VOC는 자체 분류 티켓만 셉니다. 접힘은 티켓 수에 영향을 주지 않습니다. 기간 활동이 0이어도 갱신일로 수집된 티켓은 남을 수 있습니다.</p><dl><dt>대상 티켓 이력 확인</dt><dd>{{ historyConfirmed }} / {{ targetIssues.length }}</dd><dt>후보 검색</dt><dd>{{ coverage.queriesComplete ? '완료' : '미완료' }}</dd><dt>전체 확인</dt><dd>{{ coverage.issuesComplete ?? '미확인' }} / {{ coverage.issuesTotal ?? '미확인' }}</dd><dt>댓글 · 변경 이력</dt><dd>{{ coverage.commentsComplete ? '완료' : '일부 미확인' }} · {{ coverage.historyComplete ? '완료' : '일부 미확인' }}</dd><dt>Jira REST 호출</dt><dd>{{ metrics.restRequests ?? '미확인' }}회 · 인증 요청 제외</dd><dt>응답 · 소요 시간</dt><dd>{{ metrics.responseBytes == null ? '미확인' : (metrics.responseBytes / 1024).toFixed(1) + ' KB' }} · {{ metrics.elapsedMs == null ? '미확인' : (metrics.elapsedMs / 1000).toFixed(1) + '초' }}</dd><dt>재시도 · 캐시 재사용</dt><dd>{{ metrics.retries ?? '미확인' }}회 · {{ metrics.cacheHits ?? '미확인' }}회</dd><dt>MCP · LLM 토큰</dt><dd>{{ metrics.mcpCalls ?? 0 }}회 · {{ metrics.llmTokens ?? 0 }} 토큰</dd></dl><ul v-if="coverage.missing?.length"><li v-for="(item,i) in coverage.missing" :key="i">{{ item.issueKey ? ticketLabel(item.issueKey) : '검색' }} · {{ item.source }} · {{ item.reason }}</li></ul><details v-if="run?.errors?.length"><summary>수집 오류 상세</summary><ul v-if="run?.errors?.length"><li v-for="(item,i) in run.errors" :key="i">{{ typeof item === 'string' ? item : item.message || item.reason || item.error }}</li></ul></details></div>
    </div>
  </dialog>
</section>`;
