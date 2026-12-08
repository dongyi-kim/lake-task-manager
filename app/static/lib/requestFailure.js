// Presentation only: callers own requests, retries, draft state and mutation receipts.
const read = (value, key) => { try { return value?.[key]; } catch (_) { return undefined; } };

export function userFacingFailure(error, publicMessage, metadata = {}) {
  return Object.assign(new Error(publicMessage, {cause: error}),
    error && typeof error === 'object' && !Array.isArray(error) ? error : {},
    {publicMessage, service: 'app'}, metadata);
}

export function responseFailure(body, status, fallback = 'HTTP ' + status) {
  const message = [body?.error, body?.detail, body?.message].find(value => typeof value === 'string' && value.trim());
  const error = new Error(message || fallback);
  error.status = status;
  for (const key of ['code', 'needLogin', 'retryable', 'uncertain', 'reason', 'service',
    'executed', 'partial', 'created', 'total', 'kind', 'errorKind']) {
    if (body?.[key] !== undefined) error[key] = body[key];
  }
  if (body?.detail && typeof body.detail === 'object') error.detail = body.detail;
  return error;
}

function technicalText(error) {
  if (typeof error === 'string') return error;
  const seen = new WeakSet();
  const snapshot = (value) => {
    if (typeof value === 'bigint') return String(value);
    if (!value || typeof value !== 'object') return value;
    if (seen.has(value)) return '[순환 참조]';
    seen.add(value);
    const result = Array.isArray(value) ? [] : Object.create(null);
    let keys;
    try { keys = Object.getOwnPropertyNames(value); } catch (_) { return '[상세 정보 읽기 실패]'; }
    for (const key of keys) {
      if (Array.isArray(value) && key === 'length') continue;
      const entry = read(value, key);
      if (typeof entry !== 'function' && typeof entry !== 'symbol') result[key] = snapshot(entry);
    }
    return result;
  };
  try { return JSON.stringify(snapshot(error), null, 2) || '상세 정보가 없습니다.'; }
  catch (_) { return '상세 정보를 표시하지 못했습니다.'; }
}

export function requestFailure(error, { service = 'jira', operation = 'read', context = '' } = {}) {
  if (error == null || error === '') return null;
  const value = key => read(error, key);
  const status = Number(value('status'));
  const explicit = String(value('kind') || value('errorKind') || '').toLowerCase();
  const uncertain = value('uncertain') === true;
  const partial = value('partial') === true || explicit === 'partial';
  // Cancellation after a write started can still have an unknown outcome.
  if (!uncertain && !partial && (value('name') === 'AbortError' || value('cancelled') === true)) return null;
  service = String(value('service') || service || 'jira').toLowerCase();
  const label = { jira: 'Jira', confluence: 'Confluence', bitbucket: 'Bitbucket', ai: 'AI 서비스', app: '앱' }[service] || '서비스';
  const canLogin = ['jira', 'confluence', 'bitbucket'].includes(service);
  const publicMessage = typeof value('publicMessage') === 'string' ? value('publicMessage') : '';
  const safeRead = operation === 'read';
  const loginRequired = canLogin && status !== 403 && explicit !== 'permission' && !value('authRecovered') && !value('authRecoveryPending')
    && (status === 401 || value('needLogin') === true || explicit === 'auth');
  const summaries = {
    uncertain: '처리 결과 미확정', partial: safeRead ? '일부 조회 미완료' : '일부 처리 결과 확인 필요',
    permission: '접근 권한 없음', 'not-found': '대상을 찾을 수 없음',
    'auth-recovered': '연결 복구됨', 'auth-pending': '연결 확인 중',
    auth: canLogin ? '로그인 필요' : '인증 설정 확인 필요',
    timeout: '응답 지연', busy: '서버 요청 지연', server: '서버 오류', network: '연결 실패',
    validation: '입력 확인 필요', unknown: safeRead ? '조회 실패' : '처리 실패',
  };
  const result = (kind, title, detail, canRetry = false, needsLogin = false) => ({
    kind, title, detail: publicMessage || detail, technical: technicalText(error), service, uncertain, canRetry, needsLogin,
    summary: publicMessage ? (publicMessage.match(/^.*?[.!?](?:\s|$)/u)?.[0].trim() || publicMessage) : summaries[kind],
  });
  const retryHint = safeRead
    ? '잠시 후 이 내용만 다시 불러올 수 있습니다.'
    : '입력한 내용을 유지한 채 처리 결과를 확인한 뒤 다시 진행해 주세요.';
  if (uncertain) return result('uncertain', '요청의 처리 결과를 확인해야 합니다',
    '서버에서 작업이 처리되었을 수 있습니다. 입력을 유지하고 이 화면의 결과 확인이나 같은 요청으로 이어가기 기능을 이용해 주세요.', false, loginRequired);
  if (partial && safeRead && status !== 401 && status !== 403 && !['auth', 'permission'].includes(explicit))
    return result('partial', '일부 내용을 불러오지 못했습니다',
      '불러온 내용을 유지하고 있습니다. 필요한 부분만 다시 불러올 수 있습니다.', true);
  if (partial && !safeRead) return result('partial', '일부 작업의 결과를 확인해야 합니다',
    '완료된 작업이 있을 수 있습니다. 현재 내용을 유지하고 처리 결과를 확인한 뒤 남은 작업을 진행해 주세요.', false, loginRequired);
  if (status === 403 || explicit === 'permission') return result('permission', '이 작업을 수행할 권한이 없습니다',
    `${label}에서 접근 권한을 확인하거나 관리자에게 권한을 요청해 주세요. 다른 내용은 계속 확인할 수 있습니다.`);
  if (status === 404) return result('not-found', '요청한 내용을 찾을 수 없습니다',
    '주소나 티켓 번호를 확인해 주세요. 내용이 삭제되었거나 더 이상 공개되지 않았을 수 있습니다.');
  if (value('authRecovered') === true) return result('auth-recovered', `${label} 연결을 복구했습니다`,
    safeRead ? '이 내용만 다시 불러올 수 있습니다.' : '입력한 내용을 확인한 뒤 원래 제출 버튼으로 다시 진행해 주세요.', safeRead);
  if (value('authRecoveryPending') === true) return result('auth-pending', `${label} 연결을 확인하고 있습니다`,
    '연결 확인이 아직 끝나지 않았습니다. 현재 내용을 유지한 채 다른 작업을 계속할 수 있습니다.');
  if (status === 401 || value('needLogin') === true || explicit === 'auth') return result('auth', `${label} 인증을 확인해 주세요`,
    canLogin ? '로그인을 완료한 뒤 작업을 계속할 수 있습니다. 작성 중인 내용과 현재 화면은 유지됩니다.'
      : '해당 서비스의 연결 설정에서 인증 정보를 확인해 주세요. 작성 중인 내용은 유지됩니다.', false, canLogin);
  if (status === 408 || status === 504 || ['request_timeout', 'upstream_timeout'].includes(value('reason')))
    return result('timeout', `${label} 응답을 기다리다 시간이 초과되었습니다`, retryHint, safeRead);
  if (status === 429) return result('busy', `${label} 요청이 일시적으로 많습니다`, retryHint, safeRead);
  if (status >= 500) return result('server', `${label}에서 요청을 처리하지 못했습니다`, retryHint, safeRead);
  if (value('name') === 'TypeError' || ['network', 'offline'].includes(explicit)
      || ['network_error', 'connection_error'].includes(value('reason')))
    return result('network', `${label}에 연결하지 못했습니다`, `네트워크 연결을 확인해 주세요. ${retryHint}`, safeRead);
  if ([400, 409, 422].includes(status) || explicit === 'validation') {
    return result('validation', '입력한 내용이나 현재 상태를 확인해 주세요',
      '입력값이나 최신 원문을 확인한 뒤 원래 제출 버튼으로 다시 진행해 주세요. 자세한 원인은 상세 정보에서 확인할 수 있습니다.');
  }
  return result('unknown', '요청을 완료하지 못했습니다',
    retryHint, safeRead);
}
