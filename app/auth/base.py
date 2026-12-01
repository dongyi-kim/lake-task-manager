from contextvars import ContextVar

# 상류 호출 우선순위 — **작은 값이 먼저**(provider 의 우선순위 큐가 최소값부터 꺼낸다).
#   -1 쓰기      코멘트/본문/업로드. 사용자가 만든 것이라 늦어지면 유실처럼 보이고,
#                실제로 타임아웃까지 밀리면 진짜 실패한다. 무조건 맨 앞.
#    0 사용자 조회 화면이 기다리고 있는 읽기.
#    1 백그라운드 갱신(SWR). 아무도 안 기다리므로 항상 뒤.
# prod는 한 Playwright 소유자의 비동기 실행 슬롯을 공유한다. 복사된 요청 컨텍스트에도
# 우선순위를 전달해 백그라운드 병렬 조회가 편집 준비를 앞지르지 않게 한다.
PRIO_WRITE = -1
PRIO_USER = 0
PRIO_BACKGROUND = 1

# AnyIO와 병렬 query fan-out이 복사하는 컨텍스트에 둔다.
_PRIO = ContextVar('ltm_upstream_priority', default=PRIO_USER)


def upstream_priority():
    return _PRIO.get()


class _prio_scope:
    def __init__(self, value):
        self._value = value

    def __enter__(self):
        self._token = _PRIO.set(self._value)

    def __exit__(self, *exc):
        # 이전 값으로 되돌린다(0 으로 고정하면 중첩됐을 때 바깥 문맥이 사라진다 —
        # 쓰기 문맥 안에서 백그라운드 블록을 잠깐 쓰면 쓰기 우선순위를 잃는다).
        _PRIO.reset(self._token)
        return False


class background_upstream(_prio_scope):
    """with 블록 안의 상류 호출을 백그라운드 우선순위로."""

    def __init__(self):
        super().__init__(PRIO_BACKGROUND)


class write_upstream(_prio_scope):
    """with 블록 안의 상류 호출을 **쓰기 우선순위**로.

    쓰기 자체뿐 아니라 '그 쓰기를 화면에 반영하기 위한 재조회' 도 여기에 넣는다 —
    글은 올라갔는데 화면이 안 바뀌면 사용자에겐 실패한 것과 같다."""

    def __init__(self):
        super().__init__(PRIO_WRITE)


"""AuthProvider 인터페이스 — JiraClient 는 어떤 인증인지 몰라야 한다."""


# ── XSRF (Atlassian 공통) ────────────────────────────────────────────
# Jira/Confluence/Bitbucket DC 는 **쓰기 요청(POST/PUT/DELETE)** 에 XSRF 토큰이 없으면 403 이다.
# (GET/HEAD 는 면제.) 'no-check' 헤더로 우회한다 — Atlassian 공식 방식.
# 향후 편집 기능(티켓 코멘트·필드 수정, 상태 전이 등)이 전부 이 경로를 타므로 **한 곳에서 관리**한다.
# 이 헤더는 세 제품 모두 동일하게 통한다(제품별 분기 불필요).
XSRF_HEADER = {"X-Atlassian-Token": "no-check"}
WRITE_HEADERS = {**XSRF_HEADER, "Content-Type": "application/json", "Accept": "application/json"}
# 멀티파트 업로드(첨부)용 — Content-Type 은 멀티파트 인코더가 boundary 와 함께 직접 지정하므로
# **여기서 넣으면 안 된다**(boundary 누락 → 400). XSRF·Accept 만 유지.
MULTIPART_HEADERS = {**XSRF_HEADER, "Accept": "application/json"}


class AuthProvider:
    # 여러 스레드에서 동시 GET 가능한가 (basic/PAT=True, SSO=Playwright 단일 context=False)
    supports_parallel = False

    def web_form(self, path, fields=None, *, may_commit=False):
        """Native Jira hierarchy form GET/POST; fields preserves duplicate string pairs.

        Returns {status, html, location} without following redirects. Only final
        conversion/reparent POSTs set may_commit=True for uncertain-write recovery.
        """
        raise NotImplementedError("이 provider는 Jira native form을 지원하지 않습니다")

    def post_json(self, path, json_body=None, params=None):
        """POST + JSON 응답. 쓰기(생성)·검색(Bitbucket code) 공용.
        기본 미지원 — 필요한 provider 만 구현한다. XSRF 헤더는 구현체가 WRITE_HEADERS 로 붙인다."""
        raise NotImplementedError("이 provider 는 POST 를 지원하지 않습니다")

    def put_json(self, path, json_body=None, params=None):
        """PUT + JSON 응답. 편집(필드·코멘트 수정 등)용. XSRF 필수."""
        raise NotImplementedError("이 provider 는 PUT 을 지원하지 않습니다")

    def delete(self, path, params=None):
        """DELETE. 삭제용. XSRF 필수. 응답 본문이 없을 수 있어 상태만 확인."""
        raise NotImplementedError("이 provider 는 DELETE 를 지원하지 않습니다")

    def post_multipart(self, path, filename, data, content_type=None, field="file", params=None):
        """multipart/form-data 단일 파일 업로드(첨부). XSRF 필수, Content-Type 은 인코더가 지정.
        여러 파일은 호출 측에서 파일당 한 번씩 부른다(Playwright multipart 가 같은 필드 반복 불가).
        return: 파싱된 JSON 응답(첨부 객체 리스트 등)."""
        raise NotImplementedError("이 provider 는 멀티파트 업로드를 지원하지 않습니다")

    def get_json(self, path, params=None, quiet=False):
        raise NotImplementedError

    def get_text(self, path, params=None):
        """ATOM/XML 응답용 (예: /activity 피드)."""
        raise NotImplementedError

    def get_bytes(self, path, params=None):
        """원본 바이트 + content-type 반환 (이미지/첨부 프록시용). path 가 http(s) 절대 URL 이면 그대로 사용.
        return: (bytes, content_type). 인증(쿠키/헤더)은 provider 세션을 그대로 상속."""
        raise NotImplementedError

    def close(self):
        pass


class SessionExpired(RuntimeError):
    """401/403/5xx — 세션 만료 가능. (prod SSO 는 login 재실행 필요)"""


class LoginRequired(SessionExpired):
    """세션 파일이 아직 없음 — 최초 SSO 로그인이 필요. (SessionExpired 로 함께 처리됨)"""


class PendingUpstreamOperation:
    """Observable result of an upstream job whose caller stopped waiting.

    A Playwright request cannot safely be cancelled from the FastAPI caller thread. When its
    local wait budget expires, the owner thread can still be inside Jira and can commit a write
    later. Mutation recovery keeps this process-local handle and must not issue a replacement
    write while :attr:`done` is false.

    Only non-blocking observation is exposed: an HTTP retry should return promptly with the same
    mutation id instead of creating another waiter around a hung browser call.
    """

    def __init__(self, done, result_box):
        self._done = done
        self._result_box = result_box

    @property
    def done(self):
        return bool(self._done.is_set())

    def result_now(self):
        """Return or raise the completed owner-thread outcome without waiting."""
        if not self.done:
            raise RuntimeError("upstream operation is still running")
        error = self._result_box[1]
        if error is not None:
            raise error
        return self._result_box[0]


class RequestCancelled(Exception):
    """This individual operation was cancelled before upstream dispatch.

    An enclosing multi-step mutation may already have completed earlier writes;
    this exception alone never authorizes deleting its pending mutation receipt.
    """

    executed = False


class UpstreamUnavailable(RuntimeError):
    """인증 문제가 아니라 상류/브라우저 transport 가 응답하지 않는 상태.

    SessionExpired 와 분리한다. 네트워크 timeout 뒤에 다시 ``/myself`` 를 확인하면 같은
    멎은 provider 큐에 한 번 더 매달리고, 단순 망 장애를 SSO 만료로 오인해 로그인 창까지
    띄우게 된다. 호출부는 이 예외를 503 + 회로차단기로 처리한다.
    """


class UpstreamResponseTooLarge(RuntimeError):
    """The source body cannot be decoded safely; no auth or outage inference."""

    def __init__(self, limit):
        self.limit = limit
        super().__init__("Jira 응답 크기가 안전한 처리 한도를 초과했습니다. 조회 범위나 페이지 크기를 줄여 주세요.")


class MutationPreflightUnavailable(UpstreamUnavailable):
    """A required read failed while the caller can prove no write has been attempted.

    Raise only around pre-write reads, never a multi-step mutation or a provider write.
    Unlike an uncertain commit, this proof permits clearing a newly pending receipt.
    """


class UpstreamBusy(UpstreamUnavailable):
    """Local admission/deadline refusal before an upstream operation started.

    The browser and network may be healthy, so this must not open the transport circuit breaker.
    Only the refused operation is known not to have started: an enclosing multi-step mutation
    must still preserve proof of any earlier writes before authorizing a retry.
    """


class QueryStateChanged(UpstreamBusy):
    """A read lost its mutation-generation fence; retrying the query is safe.

    This is local consistency cancellation, not a transport outage or authentication failure.
    It inherits the non-outage handling of UpstreamBusy but never describes a refused write.
    """


class MutationPreflightBusy(UpstreamBusy, MutationPreflightUnavailable):
    """Pre-write admission refusal: safely retryable without opening the outage breaker."""


class MutationOutcomeUnknown(UpstreamUnavailable):
    """A Jira write may have committed, but its result cannot yet be proven safely.

    Retrying the write blindly can create duplicate comments or tickets.  The client keeps the
    same mutation id and asks the user to retry; that retry reconciles Jira before issuing another
    write.
    """

    def __init__(self, mutation_id, message="", *, upstream_failed=False):
        self.mutation_id = str(mutation_id or "")
        self.upstream_failed = bool(upstream_failed)
        super().__init__(message or "Jira 반영 여부를 아직 확인할 수 없습니다.")


class PermissionDenied(RuntimeError):
    """The session is authenticated, but this Jira object is not visible/editable.

    Jira DC often returns the same HTTP 403 for an expired SSO session and for an issue that the
    current user cannot access.  Providers may raise this exception only after independently
    proving that the Jira identity is still alive.  Keeping it outside ``SessionExpired`` avoids
    a second global ``/myself`` probe and, more importantly, avoids opening the login flow for a
    permission problem.
    """

    status = 403

    def __init__(self, path, body=""):
        self.path = str(path or "")
        self.body = (body or "")[:400]
        super().__init__(
            f"HTTP 403 on {self.path}" + (f" — {self.body}" if self.body else ""))


class UpstreamError(SessionExpired):
    """상류 4xx/5xx — 진단용으로 status·응답 본문 미리보기를 담는다.
    401 이면 정말 세션 만료지만, 403 은 XSRF·권한, 그 외는 서버 문제일 수 있다."""

    def __init__(self, status, path, body=""):
        self.status = status
        self.body = (body or "")[:400]
        super().__init__(f"HTTP {status} on {path}" + (f" — {self.body}" if self.body else ""))
