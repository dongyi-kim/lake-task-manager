// Collection progress is independent of the report currently being explored.
// Counts describe one real stage, never an estimated overall completion rate.
const STAGES = {discovery:'대상 검색',scope:'조회 범위 확인',hydration:'원본 수집',analysis:'활동 이력 분석',
  hierarchy:'업무 계층 연결',publishing:'결과 정리',complete:'수집 완료'};
const STATES = {queued:'수집 대기',paused:'일시 중단',partial:'일부 확인',cancelled:'수집 취소',complete:'수집 완료'};
const count = value => Number.isInteger(value) && value >= 0 ? value : null;

export function trackingRunMetadata(run) {
  if (!run?.id) return null;
  const {id,status,request,updatedAt,createdAt,progress,metrics,summary,resultRevision,retry,autoContinue} = run;
  const {complete,queriesComplete,issuesTotal,issuesComplete,candidatesDiscovered} = run.coverage || {};
  return {id,status,request,updatedAt,createdAt,progress,metrics,summary,resultRevision,retry,autoContinue,
    coverage:{complete,queriesComplete,issuesTotal,issuesComplete,candidatesDiscovered},errors:(run.errors || []).slice(0,5)};
}

export function trackingProgress(run) {
  const progress = run?.progress || {}, processed = count(progress.processed), total = count(progress.total);
  const active = ['queued','running'].includes(run?.status);
  const determinate = active && processed !== null && total !== null && processed <= total;
  const seconds = Math.floor(Math.max(0,Number(run?.metrics?.elapsedMs) || 0)/1000);
  const hours = Math.floor(seconds/3600), minutes = Math.floor(seconds%3600/60);
  const elapsed = hours ? hours+'시간 '+minutes+'분' : minutes ? minutes+'분 '+seconds%60+'초' : seconds+'초';
  return {active,determinate,processed,total,elapsed,
    label:active && run?.retry ? '자동 재시도 대기' : STATES[run?.status] || STAGES[progress.stage] || '수집 중',
    count:processed === null ? '' : determinate ? processed.toLocaleString('ko-KR')+' / '+total.toLocaleString('ko-KR')+'개'
      : processed.toLocaleString('ko-KR')+'개 확인',
    currentIssue:progress.currentIssue || '',
    restRequests:count(run?.metrics?.restRequests),
    message:active && run?.retry
      ? '실패한 조회 지점에서 자동으로 다시 시도합니다 ('+run.retry.attempt+'회). '
        +(run.retry.needLogin ? '인증 복구를 기다리고 있습니다. ' : '')
        +'다음 시도: '+new Date(run.retry.nextAttemptAt).toLocaleTimeString('ko-KR')
      : (run?.errors || []).some(error => error.reason === 'TrackingLimitReached')
      ? '저장된 결과를 보존했습니다. 기간이나 대상을 줄여 새로 조회해 주세요.'
      : ['paused','partial'].includes(run?.status) ? '확보한 결과를 보존했습니다. 이어서 수집할 수 있습니다.'
      : run?.status === 'cancelled' ? '수집을 취소했습니다. 확보한 결과를 열 수 있습니다.' : ''};
}
