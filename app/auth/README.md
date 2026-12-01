# app/auth — 인증 추상화 (환경별 provider)

인증을 `AuthProvider` 인터페이스 뒤로 숨긴다. **구현체 교체만으로 환경 전환**(mock/local/prod).
`JiraClient`(app/jira)는 이 인터페이스만 알고 REST 를 호출한다.

## 파일
- **base.py** — `AuthProvider` 인터페이스 + 예외(`SessionExpired`/`LoginRequired`/`PermissionDenied`/`UpstreamError`) +
  스레드로컬 우선순위 스코프(`write_upstream`/`background_upstream`) + XSRF 헤더 상수.
- **basic.py** — Basic/PAT provider (local/docker).
- **issue_create.py** — 생성 요청의 Reporter 생략 계약과 값이 없는 실패 진단(버전·필드명·HTTP 상태).
- **inprocess.py** — jira820 **in-process** ASGI provider (mock 기본, 소켓 불필요).
- **web_forms.py** — Jira 8.20 native 계층 변경 wizard의 URL·form encoding·응답 계약.
  같은 Jira의 명시적 action만 허용하며 POST/redirect를 자동 재실행하지 않는다. 실제 hidden
  XSRF/GUID 필드는 호출자가 전달하고 최종 쓰기만 `may_commit=True`로 receipt 복구에 연결한다.
  JSON REST와 별도이며 응답 HTML은 1MiB 상한을 넘으면 잘라 쓰지 않고 실패한다.
- **sso_session.py** — Playwright **SSO** provider (prod). 브라우저 기동·로그인 흐름·서비스 probe·세션 생존 확인.
- **response_body.py** — SSO 응답의 선언된 크기·실제 바이트를 확인한 뒤 JSON/텍스트를 디코딩한다.
  JSON 32MiB·텍스트 16MiB·첨부 64MiB, 인증 확인 256KiB·오류 진단 64KiB 한도를 둔다.
  Playwright가 먼저 받은 native 응답 자체를 스트리밍 제한하는 기능은 아니다.
- **sso_store.py** — 서비스별 세션과 공유 IdP 세션 분리 저장 + legacy `jira_state.json` 마이그레이션.
- **sso_navigation.py** — LTM 로그인 창의 최상위 이동·리다이렉트 origin 수집. 사용자 브라우저 프로필은 읽지 않는다.

## Prod 세션 유지

- 서버가 약 4분마다 Jira와 활성 부가 서비스의 세션을 확인한다. 앱을 계속 사용하는 중에도
  4분마다 activity probe가 가능하며, 포커스·화면 복귀·온라인 복구 시에도 비동기로 확인한다.
- Jira probe와 무음 재인증은 client의 single-flight 경로를 공유한다. 겹친 요청은 즉시 pending을
  받고, 최근 결과는 20초 재사용한다. 주기 작업은 사용자 조회·쓰기보다 낮은 큐 우선순위를 쓴다.
- `/myself` 확인은 서비스 세션의 sliding 만료를 유지하고, 실제 만료가 확인되면 IdP 리다이렉트로
  무음 재인증한다. IdP의 절대 만료나 사용자 입력이 필요한 로그인은 자동 연장할 수 없다.
- 정상 확인 뒤 rolling 쿠키도 최대 4분 간격으로 저장한다. 서비스 파일에는 해당 서비스의 상태만,
  `sso/identity.json`에는 LTM 로그인 과정에서 관찰한 IdP origin의 상태만 저장한다.
  provider 세대와 서비스·IdP 파일 revision 검증으로 늦게 끝난 저장이 새 로그인을 덮지 못하게 한다.
- 네트워크 오류는 로그인 만료와 구분한다. `/api/status`의 `authMaintenance`에 현재 상태,
  마지막 확인·무음 복구 시각, 다음 확인 예정 시각과 실패 분류가 표시되며 비밀 값은 포함하지 않는다.

회귀 검증은 `tests/runtime/test_auth_maintenance.py`, `test_sso_navigation_ui.py`,
`tests/frontend/shell/test_auth_activity.py`에서 fake clock과 로컬 Jira·IdP를 사용한다.

## 규칙
- SSO 요청은 우선순위 대기열로 모두 수용한다. 한 비동기 Playwright 소유자에서
  일반 조회 3개·편집 준비 조회 1개·인증 확인 1개·저장 1개를 독립 실행한다. 쓰기·사용자 조회를 먼저 처리하되 오래 기다린 작업에도 차례를 준다.
  일반 큐 대기에는 시간제한을 두지 않고, 실행 시간 한도는 실제 시작부터 계산한다.
- 한 요청의 타임아웃 뒤에도 브라우저가 연결돼 있으면 같은 세션을 유지한다. 호출자 한도가
  지났는데 실제 실행이 남아 있으면 결과 핸들을 보존하고 60초 더 완료를 기다린다.
  그 사이 끝나면 같은 provider를 다시 사용하며, 계속 멈춰 있거나 연결 종료가 확인됐을 때만 격리한다.
- 이미 시작한 쓰기의 응답이 유실되면 pending operation과 durable receipt를 유지한다.
  혼잡이 다단계 쓰기 중간에 발생해도 전체 미실행으로 간주하거나 자동으로 다시 쓰지 않는다.
- SSO 세션 파일(`jira_state.json`)·크리덴셜 **커밋 금지**. 사내 prod 에 자동 테스트 금지(AGENTS.md §10).
- 연결 종료는 아직 전송하지 않은 큐 항목에만 전파한다. 이미 전송한 저장은 실제 완료까지 유지하고,
  다단계 저장 중 취소됐을 때도 전체 요청 기록을 삭제하지 않는다.
- 인증 확인은 별도 조회 용량을 사용해 히스토리·저장을 막지 않는다. 인증 갱신·세션 저장은
  이미 전송한 저장이 완료되기를 기다리고 서로 직렬화하지만, 긴 히스토리 조회와 새 편집 조회는 기다리지 않는다.
  실제 세션 만료가 다시 확인되면 직전 갱신 성공의 캐시를 건너뛰어 복구한다. 갱신은 같은 브라우저 안의
  새 쿠키 컨텍스트에서 확인한 후 전환한다. 실행 중인 읽기는 기존 컨텍스트에서 마치므로 늦은 응답의
  쿠키가 복구된 세션을 덮지 않는다. 마지막 실행이 끝나면 이전 컨텍스트를 닫고 provider·파일 revision 검증을 유지한다. provider 소유자 수는
  실제 정리가 끝날 때만 반환하므로 멈춘 브라우저가 있을 때 새 브라우저를 무한 생성하지 않는다.
- 응답 크기 초과는 인증 만료·전체 연결 장애로 처리하지 않는다. 저장 후 응답 처리에서 크기 초과나
  `MemoryError`가 발생하면 receipt를 유지하고 같은 mutation ID로 결과를 확인하여 중복 저장을 막는다.
