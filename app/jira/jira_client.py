"""
JiraClient — AuthProvider 를 주입받아 REST 호출 (어떤 인증인지 모름). 캐시 경유.
세 환경 모두 동일 REST 경로: mock=jira820 in-process(world 주입) / local=jira820 실HTTP / prod=사내 Jira.

Phase A 범위: Epic 자식 SP 롤업. (기능2·3 의 검색/활동은 후속 Phase 에서 확장)
"""

import hashlib
import heapq
from itertools import chain
import re
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date, timedelta
from html import escape, unescape
from typing import NamedTuple
from urllib.parse import unquote, urlparse
from uuid import uuid4

from app.auth.base import (LoginRequired, MutationPreflightBusy, MutationPreflightUnavailable, PermissionDenied, QueryStateChanged, SessionExpired, UpstreamBusy, UpstreamError, UpstreamUnavailable,
                           background_upstream, write_upstream)
from app.infra.cache_policy import (CacheMode, RequestReadPolicy, current_read_policy,
                                   note_read, read_scope, reduce_read_metadata, revalidating,
                                   observed_reads)
from app.infra.resource_pressure import ResourceBusy, resource_pressure
from app.infra.json_payload import encoded_size
from app.content.htmlsafe import (_CONF_RE, flatten_mentions_html, flatten_section_titles,
                       flatten_task_lists, lift_mentions_html, mark_explicit_jira_links, sanitize_html,
                       serialize_jira_html, shorten_mention_names, text_to_html, tidy_html, unproxy_media)
from app.domain.names import real_name
from app.content.sections import split_sections
from app.jira.jql import (JqlExpansionLimit, JqlUnsupported, compile_jql, fields_with_order,
                          sort_issues)
from app.jira.search_preview import search_prefix, search_preview
from app.jira.jql_execution import (group_query, partition_fields, partition_rows, plan_groups,
                                    projection_scope, row_projection_complete, selector_fields)
from app.jira.cache_policy import (JqlCachePolicy, MutationEvent,
                                   changed_predicate_fields)
from app.jira.body_search import BODY_PAGE_SIZE, is_body_projection, search_body_page
from app.jira.identity_service import JiraIdentityMixin
from app.jira.media_service import JiraMediaMixin, _is_default_avatar_url
from app.jira.mutation_recovery import (MutationReceiptStore,
                                        reconcile_attachment,
                                        reconcile_comment,
                                        reconcile_created_issue,
                                        reconcile_transition)
from app.jira.workload_service import JiraWorkloadMixin, workload_category
from app.jira.mutation_order import ordered_ticket_mutation
from app.jira.jql_budget import claim_physical_query
from app.jira.jql_scheduling import BoundedQueryScheduler
from app.jira.jql_strategy import execution_plan, hydrate_pending
from app.jira.jql_budget import budgeted_query, current_budget, validate_max_parts


# 실 Jira DC statusCategory.key → 내부 vocab (new=todo, indeterminate=inprogress, done=done)
# 설명·코멘트 HTML 안의 Jira 티켓 링크 → 언급된 티켓 추출용
_BROWSE_KEY_RE = re.compile(r"/browse/([A-Z][A-Z0-9]+-\d+)")
# 설명·코멘트 안의 링크 href (관련 문서 추출용)
_ANCHOR_RE = re.compile(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
# Confluence URL 에서 문서 제목 — /pages/{id}/{slug} 또는 /display/{space}/{slug}
_CONF_TITLE_RE = re.compile(r"/pages/\d+/([^/?#]+)|/display/[^/]+/([^/?#]+)")
_LEAKED_COLOR_RE = re.compile(
    r"\{color:(#[0-9a-f]{6})\}(.*?)\{color\}", re.I | re.S)


class _UncacheableAncestors(RuntimeError):
    """Carry a usable partial relationship result without letting Cache store it.

    A Jira 403 or an accessible-but-unlabelled ancestor does not prove the relationship is empty.
    Raising through the SWR producer preserves an older complete value when one exists; on a cold
    lookup :meth:`ticket_ancestors` unwraps ``value`` for best-effort UI without caching it.
    """

    def __init__(self, value):
        super().__init__("Jira ancestor is not visible to the current user")
        self.value = value


class _EpicMetadataUnavailable(LookupError):
    """An Epic response had no real label and therefore must not be cached as its key."""


class _UncacheablePartial(RuntimeError):
    """Best-effort tree/aggregate value that must not replace a complete cached value."""

    def __init__(self, value):
        super().__init__("Some Jira descendants could not be read")
        self.value = value


def _comment_signature(rows):
    return [[str(row.get(field) or "") for field in ("id", "date", "updated")]
            for row in rows if isinstance(row, dict)]


def _lazy_read_images(html):
    """Read projections defer offscreen image decoding; editor source stays unchanged."""
    def image(match):
        attrs = re.sub(r'''\s+(?:loading|decoding)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)''', "", match.group(1), flags=re.I)
        return '<img loading="lazy" decoding="async"' + attrs + '>'
    return re.sub(r"<img\b([^>]*)>", image, html or "", flags=re.I)


def _repair_leaked_color_macros(html):
    """일부 renderedFields 응답에 글자로 남은 안전한 hex color 매크로만 HTML로 복구한다."""
    return _LEAKED_COLOR_RE.sub(
        lambda match: '<span style="color:' + match.group(1).lower() + '">' + match.group(2) + "</span>",
        html or "")


# 이슈 링크 관계 문구 — 사내 Jira 는 inward/outward 에 서술형 장문을 넣기도 한다
# (예: "Linked issue cannot finish until this issue finishes"). 타입 이름으로 짧은 표준어를 쓴다.
_LINK_LABEL = {                       # type.name → (outward, inward)
    "blocks": ("blocks", "is blocked by"),
    "duplicate": ("duplicates", "is duplicated by"),
    "cloners": ("clones", "is cloned by"),
    "relates": ("relates to", "relates to"),
    "dependency": ("depends on", "is depended on by"),
}
_REL_MAXLEN = 22                      # 이보다 길면 서술형으로 보고 잘라낸다


def _rel_label(type_obj, outward):
    """관계 라벨 — 타입 이름 매핑 우선, 없으면 Jira 문구(길면 축약)."""
    name = (type_obj.get("name") or "").strip().lower()
    pair = _LINK_LABEL.get(name)
    if pair:
        return pair[0] if outward else pair[1]
    txt = ((type_obj.get("outward") if outward else type_obj.get("inward")) or "").strip()
    if not txt:
        return (type_obj.get("name") or "관련").strip()
    if len(txt) > _REL_MAXLEN:        # 서술형 장문 → 타입 이름으로 대체, 그것도 없으면 축약
        return (type_obj.get("name") or txt[:_REL_MAXLEN - 1] + "…").strip()
    return txt


def _conf_key(url):
    """같은 문서를 가리키는 서로 다른 URL 을 하나로 묶는 키.
    Confluence 는 같은 페이지가 여러 형태로 링크된다:
      /spaces/DL/pages/123/제목 · /pages/viewpage.action?pageId=123 · /display/DL/제목
      (+ ?src=... 쿼리, #앵커, 끝 슬래시, 제목이 바뀌어도 id 는 그대로)
    우선순위: 페이지 id > (space, 제목슬러그) > 정규화 URL."""
    u = (url or "").split("#")[0].rstrip("/")
    m = re.search(r"[?&]draftId=(\d+)", u)     # 편집(초안) 모드 — resumedraft.action?draftId=...
    if m:
        return "draft:" + m.group(1)
    m = re.search(r"[?&]pageId=(\d+)", u)
    if m:
        return "id:" + m.group(1)
    u = u.split("?")[0].rstrip("/")
    m = re.search(r"/pages/(\d+)", u)
    if m:
        return "id:" + m.group(1)
    m = re.search(r"/display/([^/]+)/([^/]+)$", u)
    if m:
        sp = unquote(m.group(1)).strip().lower()
        ti = unquote(m.group(2)).replace("+", " ").strip().lower()
        return f"sp:{sp}/{ti}"
    return "u:" + u.lower()


def _abs_url(url, base):
    """상대경로면 base 를 붙여 절대 URL 로.

    사내 Confluence 링크는 본문에 "/display/DL/문서" 처럼 **상대경로**로 들어오는 경우가 있다.
    그대로 두면 브라우저가 우리 앱(localhost) 기준으로 해석해 엉뚱한 곳(404)으로 가고,
    같은 호스트로 보이니 run.py 의 외부링크 훅도 타지 않아 시스템 브라우저가 아예 안 뜬다.
    """
    u = (url or "").strip()
    if not u or "://" in u or u.startswith("//") or u.startswith("mailto:"):
        return u
    if not u.startswith("/"):
        return u                                   # 앵커(#…) 등은 손대지 않는다
    return (base or "").rstrip("/") + u if base else u


#: 제목이라 부르기 어려운 값들 — 이게 나오면 URL 슬러그도 링크 텍스트도 쓸모가 없었다는 뜻이다.
#: (Confluence 의 옛 링크 `/pages/viewpage.action?pageId=…` 에는 제목이 아예 없다.)
_WEAK_TITLES = {"", "page", "pages", "viewpage.action", "confluence 문서", "문서"}


def _weak_title(t, url=""):
    tt = (t or "").strip().lower()
    if tt in _WEAK_TITLES:
        return True
    # URL 을 그대로 제목처럼 쓰고 있으면 그것도 제목이 아니다
    return bool(url) and tt == (url or "").strip().lower()


#: Confluence 의 'Jira 이슈' 매크로가 자동으로 다는 링크 관계. 사람이 붙인 참고 문서가 아니다.
_MENTION_RELS = ("mentioned in", "mentioned on", "is mentioned in", "wiki page")


def _is_mention_link(r):
    rel = (r.get("rel") or "").strip().lower()
    if rel:
        return any(k in rel for k in _MENTION_RELS)
    return False


def _conf_title(url, text=None):
    """문서 제목 — URL 슬러그 우선, 없으면 **링크 텍스트**로 폴백.
    편집(초안) 모드 URL(/pages/resumedraft.action?draftId=...)에는 제목이 없어서
    링크 텍스트가 유일한 단서다."""
    m = _CONF_TITLE_RE.search(url or "")
    slug = (m.group(1) or m.group(2)) if m else None
    if slug:
        t = unquote(slug).replace("+", " ").strip()
        if t:
            return t
    t = re.sub(r"<[^>]+>", "", text or "").strip()      # 앵커 안 텍스트(태그 제거)
    t = unescape(t)
    return t or "Confluence 문서"

from app.domain.progress import VOC_COMPONENT, norm_cat   # VoC 판정 기준 + status→분류 단일 소스
_norm_cat = norm_cat                             # 하위 호출부 호환용 별칭


_wl_category = workload_category                 # 하위 호출부 호환용 별칭


def _started_from(created, updated, cat):
    """착수일(Started) 추정 — 진행중/완료면 created~updated 사이 1/3 지점, To Do 면 None. (결정적)"""
    if cat == "todo" or not created or not updated:
        return None
    try:
        da, db = date.fromisoformat(created[:10]), date.fromisoformat(updated[:10])
        return (da + timedelta(days=max((db - da).days, 0) // 3)).isoformat()
    except Exception:
        return None


def _comp_of(f):
    """대표 Component 이름. VoC 성 판정을 위해 '사용자 VoC' 가 있으면 그걸, 없으면 첫 컴포넌트."""
    comps = [c.get("name") for c in (f.get("components") or [])]
    return VOC_COMPONENT if VOC_COMPONENT in comps else (comps[0] if comps else None)


def _normalize_issue(raw, sp_field):
    f = raw.get("fields", {}) or {}
    status = (f.get("status") or {})
    cat = _norm_cat((status.get("statusCategory") or {}).get("key"))
    return {
        "key": raw.get("key"),
        "type": (f.get("issuetype") or {}).get("name", ""),
        "sp": f.get(sp_field),          # None 이면 누락 → progress.sp_of 가 기본값 적용
        "statusCategory": cat,          # todo | inprogress | done
        "labels": f.get("labels", []) or [],
        "component": _comp_of(f),       # VoC 성 판정용 (progress 에서 항상 제외)
        "assignee": ((f.get("assignee") or {}).get("name")),
        "updated": f.get("updated"),
    }


def _display_node(raw, sp_field, with_subs=False):
    """WBS Gantt 트리 표시용 상세 노드(요약·타입·상태·일정·SP + Sub-Task). progress 계산과 별개."""
    f = raw.get("fields", {}) or {}
    st = f.get("status") or {}
    node = {
        "key": raw.get("key"),
        "type": (f.get("issuetype") or {}).get("name", ""),
        "summary": f.get("summary") or raw.get("key"),
        "statusName": st.get("name", ""),
        "updated": f.get("updated") or None,
        "statusCat": _norm_cat((st.get("statusCategory") or {}).get("key")),
        "start": (f.get("created") or "")[:10] or None,
        "end": (f.get("duedate") or f.get("resolutiondate") or f.get("updated") or "")[:10] or None,
        "sp": f.get(sp_field),
        "component": _comp_of(f),        # Bug/VoC '보지 않기' 시각 토글용
    }
    if with_subs:
        subs = []
        for s in (f.get("subtasks") or []):
            sf = s.get("fields", {}) or {}
            sst = sf.get("status") or {}
            subs.append({
                "key": s.get("key"),
                "type": (sf.get("issuetype") or {}).get("name", "Sub-Task"),
                "summary": sf.get("summary") or s.get("key"),
                "statusName": sst.get("name", ""),
                "updated": sf.get("updated") or None,
                "statusCat": _norm_cat((sst.get("statusCategory") or {}).get("key")),
                "component": _comp_of(sf),
            })
        node["children"] = subs
    return node


# 원문이 HTML 인지 — **블록 태그**가 보일 때만 True.
# 보수적으로 보는 이유 두 가지:
#   · "a < b" 같은 평문을 HTML 로 오인하면 sanitize 가 내용을 잘라먹는다.
#   · 평문 설명에 <b>x</b> 처럼 인라인 태그를 그냥 적어 두는 경우가 있다(그대로 보여야 한다).
# WYSIWYG 로 저장된 HTML 이면 <p> 같은 블록 태그가 반드시 하나는 있다.
_HTMLISH_RE = re.compile(
    r"</(?:p|div|ul|ol|li|table|tr|td|h[1-6]|blockquote|pre)>"
    r"|<br\s*/?>|<(?:p|div|table|ul|ol|blockquote|pre|h[1-6])[\s>]", re.I)


# 우선순위 '미지정' — 사내 Jira 는 미설정을 'Unclassified' 로 준다.
# 화면엔 '미지정' 으로 보여야 하므로 여기서 None 으로 정규화하고, 표기는 프론트가 정한다.
_UNSET_PRIORITY = {"unclassified", "none", "not set", "undefined", "-", ""}


def _prio(name):
    n = (name or "").strip()
    return None if n.lower() in _UNSET_PRIORITY else n



def _looks_like_html(s):
    return bool(s) and bool(_HTMLISH_RE.search(str(s)))


def _log_sections(key, view):
    """영역 분할/표 판정 결과를 콘솔(stderr)에 한 줄로.

    prod 데이터는 반출할 수 없으니 화면 대신 **로그로** 원인을 본다.
    구분선이 하나도 없는 평범한 티켓에서는 조용하다(불필요한 잡음 방지).
    """
    secs = view.get("descriptionSections") or []
    titled = [s for s in secs if s.get("title")]
    if not titled:
        # 구분선이 있을 법한데 못 잘랐다면 그것도 알려준다
        if "===" in (view.get("descriptionHtml") or ""):
            print("[sections] %s: 구분선 미검출 (=== 은 있으나 영역으로 안 갈림)" % key,
                  file=sys.stderr)
        return
    parts = []
    for s in secs:
        name = s.get("title") or "(머리말)"
        if s.get("kv"):
            parts.append("'%s' 표%d행" % (name, len(s["kv"])))
        else:
            why = s.get("kvSkip") or "-"
            parts.append("'%s' 본문(%s)" % (name, why))
    # (dev 진단용 — prod 로그를 채워 제거. 필요하면 LAKE_DEBUG 로 되살릴 것.)


def _pri_rank(name):
    from app.domain.mytasks import pri_rank           # 등급 판정은 mytasks 가 단일 소스(P{n} 접두사 우선)
    return pri_rank(name)


_CB_INPUT_RE = re.compile(r"<input\b[^>]*>", re.I)
_CB_TYPE_RE = re.compile(r"""type\s*=\s*['"]?\s*checkbox""", re.I)
_CB_CHECKED_RE = re.compile(r"""\s+checked(\s*=\s*(?:"[^"]*"|'[^']*'|[^\s/>]+))?""", re.I)
_CB_ID_RE = re.compile(r"""\bid\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s/>]+))""", re.I)


def _apply_checked(tag, checked):
    """`<input …>` 태그 문자열의 checked 만 설정/해제(나머지 속성 보존)."""
    tag = _CB_CHECKED_RE.sub("", tag)                 # 기존 checked 제거(중복 방지)
    if not checked:
        return tag
    if tag.endswith("/>"):
        return tag[:-2].rstrip() + ' checked="checked" />'
    return tag[:-1].rstrip() + ' checked="checked">'


def _tag_id(tag):
    m = _CB_ID_RE.search(tag)
    return (m.group(1) or m.group(2) or m.group(3)) if m else None


def _set_checkbox(html, index, checked, cbid=None):
    """HTML 원문에서 대상 `<input type=checkbox>` 의 checked 만 뒤집어 돌려준다.

    **id 우선, index 폴백**: cbid 가 주어지고 그 id 를 가진 체크박스가 있으면 그걸 짚는다
    (체크박스가 추가/삭제·순서변경돼도 정확). 없으면 index 번째(0-based)로 짚는다
    (prod 가 상태변경마다 id 를 재발급해 id 가 안 맞을 때의 폴백). 못 찾으면 None.
    나머지 속성(id·dir 등)과 문서의 다른 부분은 그대로 둔다 — 체크 상태 하나만 바꾼다."""
    boxes = [m for m in _CB_INPUT_RE.finditer(html) if _CB_TYPE_RE.search(m.group(0))]
    m = None
    if cbid:
        cbid = str(cbid)
        for b in boxes:
            if _tag_id(b.group(0)) == cbid:
                m = b
                break
    if m is None:                                     # id 없거나 못 찾음 → index 폴백
        if index is None or index < 0 or index >= len(boxes):
            return None
        m = boxes[index]
    tag = _apply_checked(m.group(0), checked)
    return html[:m.start()] + tag + html[m.end():]


#: 우리가 저장한 체크박스 HTML(`<p dir="auto"><input … type="checkbox">…</p>`)이 **이스케이프된 채**
#: 렌더돼 온 것을 되살린다. 사내 prod(JEDITOR)는 이 HTML 을 네이티브 체크박스로 렌더하지만,
#: 로컬 mock(jira820)의 표준 wiki 렌더러는 raw HTML 을 글자로 이스케이프한다(`&lt;input …&gt;`가
#: 화면에 그대로 보임). 그 이스케이프된 체크박스 문단만 실제 HTML 로 되돌려 로컬도 prod 처럼 렌더.
#: `<p dir="auto">` 뿐 아니라 dir 이 없는 `<p>`(정화가 dir 을 떼면 이 형태)도 되살린다.
_ESC_CB_PARA = re.compile(
    r'&lt;p(?:\s[^&]*?)?&gt;(.*?)&lt;/p&gt;', re.I | re.S)
_ESC_CB_INPUT = re.compile(r'&lt;input\b(.*?)/?\s*&gt;', re.I | re.S)


def _revive_checkboxes(html):
    if not html or "&lt;input" not in html:
        return html

    def one(m):
        def checkbox(match):
            attrs = match.group(1)
            if not _CB_TYPE_RE.search(attrs):
                return match.group(0)
            return '<input' + attrs + '>'

        body, count = _ESC_CB_INPUT.subn(checkbox, m.group(1))
        if not count or body == m.group(1):
            return m.group(0)
        # ★ `<p>` 로 다시 감싸지 않는다 — 이 조각은 이미 jira820 이 만든 바깥 `<p>` 안이라,
        #    `<p>` 를 넣으면 p 안의 p 가 돼(브라우저가 빈 p 로 쪼갬) 줄간격이 크게 벌어졌다.
        #    체크박스를 **인라인**으로 두면 바깥 p 안에서 줄바꿈(<br>)만으로 깔끔히 나열된다.
        return body

    return _ESC_CB_PARA.sub(one, html)


def _checkbox_states(raw_field):
    """raw 필드(원문 HTML/wiki)에서 체크박스의 (checked, id) 를 **문서 순서대로** 뽑는다.

    저장은 우리가 raw 에 하므로(우리 _set_checkbox 가 checked 를 정확히 남긴다) raw 가 상태의
    진실이다. prod 의 renderedFields(JEDITOR 서버 렌더)는 checked 를 input 에 안 싣고 je_rdata
    JSON 에 두기도 해, 렌더만 보면 늘 해제로 보인다 → raw 에서 상태를 읽어 렌더에 덧씌운다."""
    out = []
    for m in _CB_INPUT_RE.finditer(raw_field or ""):
        tag = m.group(0)
        if _CB_TYPE_RE.search(tag):
            out.append((bool(_CB_CHECKED_RE.search(tag)), _tag_id(tag)))
    return out


_SANITIZED_CB_RE = re.compile(r'<input\b[^>]*\btkt-cb\b[^>]*>', re.I)


def _sync_checkboxes(rendered_html, raw_field):
    """정화된 렌더 HTML 의 체크박스들에 raw 의 상태(checked)·id 를 **순서대로 덧씌운다**.
    렌더 순서 = 원문 순서라 index 로 매칭. raw 에 체크박스가 없으면 그대로 둔다(무영향)."""
    states = _checkbox_states(raw_field)
    if not states or "tkt-cb" not in (rendered_html or ""):
        return rendered_html
    i = [0]

    def repl(m):
        n = i[0]
        i[0] += 1
        if n >= len(states):
            return m.group(0)
        checked, cid = states[n]
        tag = re.sub(r'\s+checked(="[^"]*")?', "", m.group(0), flags=re.I)
        tag = re.sub(r'\s+data-cb-id="[^"]*"', "", tag, flags=re.I)
        ins = (" checked" if checked else "") + (' data-cb-id="%s"' % escape(cid, quote=True) if cid else "")
        return (tag[:-2].rstrip() + ins + " />") if tag.endswith("/>") else (tag[:-1].rstrip() + ins + ">")

    return _SANITIZED_CB_RE.sub(repl, rendered_html)


def _build_ticket_view(raw, sp_field, jira_base="", epic_field=None, epic_name_field=None, *, detail="full"):
    """티켓 상세 다이얼로그용 리치 뷰(순수 함수 — 테스트 용이).
    description: prod 의 renderedFields.description(HTML)이 있으면 **sanitize**, 없으면 평문→escape+nl2br.
    """
    f = raw.get("fields", {}) or {}
    if detail != "summary":
        rendered = raw.get("renderedFields") or {}
        rhtml = rendered.get("description")
        raw_desc = f.get("description")
        if rhtml and str(rhtml).strip():
            # 렌더 HTML 로 리치 내용을 그리되, 체크박스의 상태·id 는 **raw 원문**에서 덧씌운다
            # (prod renderedFields 는 checked 를 input 에 안 실어 늘 해제로 보이던 문제).
            desc = _sync_checkboxes(tidy_html(sanitize_html(_revive_checkboxes(rhtml))), raw_desc)
            desc = mark_explicit_jira_links(desc, raw_desc)
            desc, fmt = shorten_mention_names(desc), "html"
        elif _looks_like_html(raw_desc):
            # 사내 인스턴스는 WYSIWYG 에디터(Jira Editor 계열 — 'jePanel_*' class)를 써서
            # fields.description **원문 자체가 HTML** 이다. 이때 평문 취급하면 태그가
            # 글자로 보인다(<p>안녕하세요</p>). renderedFields 가 빌 때의 방어. (raw 라 상태 이미 정확)
            desc = mark_explicit_jira_links(tidy_html(sanitize_html(raw_desc)), raw_desc)
            desc, fmt = shorten_mention_names(desc), "html"
        else:
            desc, fmt = tidy_html(text_to_html(raw_desc or "")), "text"
    st = f.get("status") or {}
    itype = f.get("issuetype") or {}

    def _rn(u):
        u = u or {}
        return real_name(u.get("displayName") or u.get("name")) if u else None

    def _display_name(u):
        u = u or {}
        return (u.get("displayName") or u.get("name")) if u else None

    key = raw.get("key", "")
    view = {
        "key": key,
        "summary": f.get("summary", ""),
        "type": itype.get("name", ""),
        "subtask": bool(itype.get("subtask")),
        "status": st.get("name", ""),
        "statusCategory": _norm_cat((st.get("statusCategory") or {}).get("key")),
        "priority": _prio((f.get("priority") or {}).get("name")),
        # 등급(0=가장 급함)은 '내 Task' 와 **같은 표**를 쓴다. 화면마다 따로 매기면 같은 티켓이
        # 화면에 따라 다른 아이콘으로 보인다(Blocker 가 여기선 보통, 저기선 최우선).
        "priRank": _pri_rank((f.get("priority") or {}).get("name")),
        "assignee": _rn(f.get("assignee")),
        "reporter": _rn(f.get("reporter")),
        # FieldEdit/@멘션 기본 후보는 같은 issue 응답의 full displayName을 재사용한다.
        # 화면 본문은 짧은 본명을 유지하고, 후보 목록만 별도 사용자 호출 없이 완전한 이름을 쓴다.
        "assigneeDisplay": _display_name(f.get("assignee")),
        "reporterDisplay": _display_name(f.get("reporter")),
        # 프로필 이미지 조회용 사용자 id (displayName 이 아니라 Jira username)
        "assigneeId": ((f.get("assignee") or {}).get("name")
                       or (f.get("assignee") or {}).get("key")),
        "reporterId": ((f.get("reporter") or {}).get("name")
                       or (f.get("reporter") or {}).get("key")),
        "created": f.get("created") or None,
        "updated": f.get("updated") or None,
        # 시작일 — 실 Jira 에 필드가 없어 현안 화면과 동일한 파생 규칙(_started_from)을 쓴다
        "started": _started_from((f.get("created") or "")[:10],
                                 f.get("updated"),
                                 _norm_cat((st.get("statusCategory") or {}).get("key"))),
        "due": f.get("duedate") or None,
        "resolved": f.get("resolutiondate") or None,
        # Own ticket worklogs, including completion-transition entries. Jira's
        # aggregate timespent also includes children and must not be used here.
        "timeSpentSeconds": f.get("timespent"),
        "labels": f.get("labels") or [],
        "components": [c.get("name") for c in (f.get("components") or []) if c.get("name")],
        "sp": f.get(sp_field),
        # 소속 Epic — 편집(Epic Link)과 표시에 함께 쓴다. 계보 패널은 별도 조회지만,
        # 이 값이 있어야 "지금 무엇에 속해 있나" 를 한 번의 응답으로 알 수 있다.
        "epicKey": (f.get(epic_field) if epic_field else None) or None,
        # Epic 티켓 자체를 최근 항목/선택기에서 즉시 재사용할 때 쓰는 단축 이름.
        # 상세 응답에 이미 포함된 필드만 전달하므로 사용자 조작 시 추가 Jira 호출은 없다.
        "epicName": (f.get(epic_name_field) if epic_name_field else None) or None,
        "url": (jira_base.rstrip("/") + "/browse/" + key) if jira_base else "",
    }
    if detail != "summary":
        view.update(descriptionHtml=desc, descriptionFormat=fmt)
        if detail == "full":
            # '=== 제목 ===' 구분선으로 나눈 UI 영역. MCP 단일 본문 모드는 사용하지 않는다.
            view["descriptionSections"] = split_sections(desc)
    return view


class _CachedJqlLeafResult(NamedTuple):
    issues: list
    source: dict


class _ProviderStartupFailure(NamedTuple):
    """Only immutable diagnostic values survive a launch attempt, never exception tracebacks."""

    exception_type: type
    message: str
    status: int | None = None
    body: str = ""

    @classmethod
    def capture(cls, exc):
        if isinstance(exc, UpstreamError):
            return cls(UpstreamError, f"SSO 연결을 시작하지 못했습니다(HTTP {int(exc.status)}).",
                       int(exc.status))
        # Driver errors may include authenticated URLs or headers. Share only the classification;
        # neither the cooldown cache nor the HTTP/MCP response needs the original diagnostic text.
        for kind, message in (
                (LoginRequired, "저장된 SSO 세션이 없습니다. 로그인이 필요합니다."),
                (SessionExpired, "SSO 인증 세션을 확인할 수 없습니다. 로그인을 확인해 주세요."),
                (UpstreamBusy, "Jira 연결을 준비 중입니다. 잠시 후 다시 시도해 주세요."),
                (KeyboardInterrupt, "SSO 브라우저 기동이 중단되었습니다."),
                (SystemExit, "SSO 브라우저 기동이 중단되었습니다.")):
            if isinstance(exc, kind):
                return cls(kind, message)
        return cls(UpstreamUnavailable, "SSO 브라우저를 시작하지 못했습니다. 잠시 후 다시 시도해 주세요.")

    def new_exception(self):
        if self.exception_type is UpstreamError:
            error = UpstreamError(self.status, "", self.body)
            error.args = (self.message,)
            return error
        return self.exception_type(self.message)


class JiraClient(JiraIdentityMixin, JiraMediaMixin, JiraWorkloadMixin):
    JQL_CACHE_VERSION = 2
    JQL_SNAPSHOT_TTL = 30 * 60
    # Epic 제목/상태는 일반 티켓 본문보다 훨씬 덜 바뀌고 Task·Workload·WBS 전역에서 반복된다.
    # 일반 issue TTL(기본 15분)보다 길고 한 근무일을 넘겨 유지하되 Epic 수정 성공 시
    # _invalidate_ticket()이 즉시 이 전용 항목을 비워, 긴 TTL이 사용자 수정 반영을 늦추지는
    # 않게 한다. 외부 Jira에서 직접 바꾼 이름도 다음 근무일에는 자연히 다시 확인한다.
    EPIC_META_TTL = 12 * 3600
    JQL_LEAF_RESULT_LIMIT = 10_000
    JQL_BOOTSTRAP_RESULT_LIMIT = 50_000
    JQL_BODY_AGGREGATE_LIMIT = 32 * 1024 * 1024
    PROVIDER_WAIT_SECONDS = 1
    PROVIDER_RETRY_SECONDS = 20
    SWR_MAX_PENDING = 8

    def __init__(self, settings, cache):
        self.s = settings
        self.cache = cache
        self.env = settings.jira_env
        # ★ dev 세계는 **`today` 기준으로 매 프로세스 재생성**된다(app/mock/world.py). 그런데
        #   캐시는 파일이라 자정을 넘겨 살아남는다 — 그러면 **어제 세계의 티켓과 오늘 세계의
        #   티켓이 한 화면에 섞인다.** 실측: 자정을 넘긴 뒤 DL-9090 의 자식이 3건인데 캐시가
        #   1건만 물고 있어 "하위 Sub-Task 1/1 완료"로 나왔고, 그 상태로 테스트 4건이 깨졌다
        #   (코드는 멀쩡했다 — 이 부류가 제일 찾기 어렵다).
        #   네임스페이스에 세계의 날짜를 넣으면 날이 바뀌는 순간 옛 항목이 저절로 안 걸린다.
        #   prod 는 실 Jira 라 해당 없다 — dev(mock/local)에만 붙인다.
        if self.env in ("mock", "local"):
            try:
                from datetime import date
                self.env = f"{self.env}@{date.today().isoformat()}"
            except Exception:
                pass
        # provider 는 lazy 생성 — 임포트/기동 시 Chrome 을 띄우거나 세션 없음으로 크래시하지 않는다.
        self._provider = None
        self._provider_built = False
        self._provider_lock = threading.Lock()   # provider lazy 생성 경쟁 방지(부팅 warm + 첫 요청 동시 접근)
        self._provider_generation = 0            # old storage snapshot이 새 로그인 state를 덮지 못하게
        self._provider_startup = None            # (generation, Future), shared by overlapping callers
        self._provider_startup_failure = None    # (monotonic retry time, immutable failure details)
        self._session_state_persist_lock = threading.Lock()
        self._session_state_persist_at = 0.0
        self._renew_at = {}          # 서비스별 마지막 무음갱신 시도 시각(스로틀)
        self._renew_locks = {}
        self._renew_guard = threading.Lock()
        self._renew_results = {}
        self._bg_lock = threading.Lock()
        self._bg_pool = None
        self._bg_inflight = set()
        self._timeline_failures = {}  # Bounded scalar failures, never exceptions/tracebacks.
        # 포커스 복귀가 여러 번 겹치거나 브라우저 탭이 둘 이상이어도 /myself 확인과
        # silent SSO 갱신은 하나만 수행한다. 겹친 요청에는 pending 또는 직전 결과를 반환한다.
        self._auth_probe_lock = threading.Lock()
        self._auth_probe_at = 0.0
        self._auth_probe_result = None
        self._auth_maintenance = {"state": "unchecked", "lastAttemptAt": None,
                                  "lastCheckedAt": None, "lastRenewedAt": None,
                                  "nextCheckAt": None, "failure": None}
        self._jql_lock_guard = threading.Lock()
        self._jql_locks = {}
        # Preserve the established parallel limit until a four-worker candidate qualifies.
        self._query_scheduler = BoundedQueryScheduler(capacity=8)
        self._jql_policy = JqlCachePolicy(self)
        self._mutation_receipts = MutationReceiptStore(self.cache, self.env, scope=self.mutation_scope())
        # 세션 사용자 캐시도 함께 버린다. 안 그러면 로그인 직후에도 옛 판정(빈 사용자)이
        # TTL 동안 남아 매니저 여부·본인 댓글 판정이 계속 틀린다.
        try:
            self.cache.invalidate(f"myself:{self.env}")
        except Exception:
            pass

    @property
    def provider(self):
        # Healthy reads need no startup coordination. Keep one captured reference and recheck
        # its identity so a concurrent login/reset cannot turn this return value into None or a
        # different provider than the one whose health was checked.
        ready = self._provider
        if (self._provider_built and ready is not None and not getattr(ready, "broken", False)
                and ready is self._provider):
            return ready
        # Never hold the state lock during Chromium startup. Otherwise every waiting HTTP/MCP
        # worker can repeat a failed 20-second launch in series, including after a new login.
        old = None
        with self._provider_lock:
            if self._provider_built:
                if not getattr(self._provider, "broken", False):
                    return self._provider
                if self.upstream_down():
                    raise UpstreamUnavailable(
                        getattr(self, "_upstream_reason", "") or "Jira 연결 복구 대기 중")
                old = self._provider
                self._provider = None
                self._provider_built = False
                self._provider_generation += 1
            failure = self._provider_startup_failure
            if failure and time.monotonic() < failure[0]:
                raise failure[1].new_exception() from None
            attempt = self._provider_startup
            owner = attempt is None
            if owner:
                attempt = (self._provider_generation, Future())
                self._provider_startup = attempt
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

        generation, future = attempt
        if owner:
            candidate, failure = None, None
            try:
                candidate = self._make_provider()
            except BaseException as exc:  # Wake followers even if the creator exits unexpectedly.
                failure = _ProviderStartupFailure.capture(exc)
            with self._provider_lock:
                current = (self._provider_startup is attempt
                           and self._provider_generation == generation)
                if current:
                    self._provider_startup = None
                    if failure is not None:
                        self._provider_startup_failure = (
                            time.monotonic() + self.PROVIDER_RETRY_SECONDS, failure)
                        future.set_result(failure)
                    else:
                        self._provider = candidate
                        self._provider_built = True
                        self._provider_generation += 1
                        self._provider_startup_failure = None
                        future.set_result(candidate)
                elif not future.done():
                    future.set_result(_ProviderStartupFailure(
                        UpstreamBusy, "인증 상태가 갱신되었습니다. 다시 시도해 주세요."))
                discard_candidate = not current and candidate is not None and candidate is not self._provider
            if discard_candidate:
                try:
                    candidate.close()
                except Exception:
                    pass
        result = future.result()
        if isinstance(result, _ProviderStartupFailure):
            raise result.new_exception() from None
        return result

    def warm_session(self):
        """부팅 시 **백그라운드로** 인증 세션을 미리 데운다(prod 전용).
        provider(헤드리스 Chromium)+세션 로드+/myself 확인을 앱 창 기동과 **병렬**로 끝내
        SPA 의 첫 데이터 요청이 Chromium 기동을 기다리지 않게 한다. 실패는 무해(창 SSO 가 처리).
        세션 파일이 없으면(첫 로그인) 조용히 건너뛴다."""
        if self.env != "prod":
            return
        try:
            self.current_user()          # provider 생성(Chromium) + 세션 로드 + /myself 검증
        except Exception:
            pass

    RENEW_THROTTLE_SEC = 30          # 같은 서비스를 이 간격 안엔 다시 무음갱신하지 않는다
    #: UI가 캐시만 읽거나 창을 닫아 놓아도 Jira 포함 세션을 확인한다.
    KEEPALIVE_EVERY = 240

    def _renew_service(self, name, *, force=False):
        """세션이 죽은 서비스(예: Confluence)를 **창 없이** 다시 인증 시도(prod SSO 전용). 성공 시 True.

        Jira 와 Confluence 는 도메인이 달라 SSO 쿠키·세션이 **따로** 만료된다 — Jira 는 살아 있어도
        Confluence 만 죽는 일이 흔하다(그때 문서제목 조회·검색이 계속 401). renew_silent 는 headless
        컨텍스트에서 서비스로 이동해 IdP 리다이렉트만으로 세션을 되살린다(사람 입력 불필요할 때).
        renew_silent 없는 provider(basic/inprocess=dev)면 no-op. 실패 반복으로 매 요청이 12초씩
        낭비되지 않게 서비스별로 스로틀한다."""
        fn = getattr(self.provider, "renew_silent", None)
        if not fn:
            return False
        tgt = next(((b, paths) for nm, b, paths in getattr(self.s, "auth_targets", [])
                    if (nm or "").lower() == name.lower()), None)
        if not tgt:
            return False
        key = name.lower()
        with self._renew_guard:
            lock = self._renew_locks.setdefault(key, threading.Lock())
        with lock:
            now = time.monotonic()
            if not force and key in self._renew_at and now - self._renew_at[key] < self.RENEW_THROTTLE_SEC:
                return self._renew_results.get(key, False)
            provider = self.provider
            generation = self._provider_generation
            store = self.sso_store()
            revision = store.revision(key)

            def save(state):
                with self._provider_lock:
                    if (provider is self._provider and generation == self._provider_generation
                            and not getattr(provider, "broken", False)):
                        return store.save_if_unchanged(key, state, revision)
                return False

            try:
                result = bool(provider.renew_silent([tgt], save_cb=save))
            except UpstreamBusy:
                raise
            except Exception:
                result = False
            if provider is not self._provider or generation != self._provider_generation:
                return False
            self._renew_at[key] = time.monotonic()
            self._renew_results[key] = result
            return result

    def keepalive_auth(self):
        """Jira와 활성화된 부가 서비스의 세션을 확인·무음 갱신한다. prod 전용.

        SSO 쿠키는 **도메인별로 따로 만료**된다 — Jira 는 멀쩡한데 Confluence 만 죽는 일이 흔하다.
        지금까지는 그걸 **검색이 401 을 맞고 나서야** 알았다: 그 순간 무음갱신을 돌리는데
        실패하면 RENEW_THROTTLE_SEC 동안 재시도조차 안 해서, 사용자에겐 '검색을 켜면 한동안
        Confluence 결과가 안 나온다' 로 보였다(리포트된 그 증상).

        → 사람이 쓰기 전에 뒤에서 미리 살려 둔다. 사용자 요청 뒤로 밀리도록 **백그라운드
          우선순위**로 넣는다(검색·화면 조회가 이것 때문에 늦어지면 본말전도다)."""
        if self.env != "prod":
            return
        self.proactive_auth_probe()
        from app.auth.base import PRIO_BACKGROUND, _prio_scope
        for name, base, paths in getattr(self.s, "auth_targets", []):
            if (name or "").lower() == "jira":
                continue                       # Jira는 위의 공통 single-flight coordinator가 담당
            if (name or "").lower() == "bitbucket" and not getattr(self.s, "bitbucket_enabled", False):
                continue                       # 안 켠 서비스는 건드리지 않는다(인증 소음)
            probe = (paths or [None])[0]
            if not probe:
                continue
            try:
                with _prio_scope(PRIO_BACKGROUND):
                    self.provider.get_json(base.rstrip("/") + probe, quiet=True)
            except SessionExpired:
                with _prio_scope(PRIO_BACKGROUND):
                    self._renew_service(name)
            except Exception:
                pass                           # 망 문제 등 — 다음 주기에 다시 본다

    def _conf_get_json(self, url, params=None):
        """Confluence REST 조회 — 401(SessionExpired)이면 **Confluence 세션만** 무음 갱신 후 한 번
        재시도(자가치유). 갱신도 실패하면 원래 예외를 그대로 올린다(라우트가 needLogin 처리)."""
        try:
            return self.provider.get_json(url, params=params)
        except SessionExpired:
            if self._renew_service("Confluence"):
                return self.provider.get_json(url, params=params)
            raise

    def _make_provider(self):
        if self.env == "local":
            from app.auth.basic import BasicAuthProvider
            return BasicAuthProvider(self.s.jira_base, self.s.jira_user,
                                     self.s.jira_token, self.s.jira_auth)
        if self.env == "prod":
            # 세션 없으면 SsoSessionProvider 가 LoginRequired 를 던짐 → 라우트가 needLogin 처리.
            from app.auth.sso_session import SsoSessionProvider
            return SsoSessionProvider(self.s.jira_base, self.sso_store())
        # mock: jira820 을 in-process(ASGI)로 — 이 프로젝트 world 주입. HTTP 소켓/run_fake 불필요.
        from app.auth.inprocess import InProcessProvider
        return InProcessProvider()

    def sso_store(self):
        """SSO 세션 저장소 — 서비스별 파일. 한 서비스를 갱신해도 나머지가 안 날아간다."""
        from app.auth.sso_store import SsoStore
        if getattr(self, "_sso_store", None) is None:
            self._sso_store = SsoStore(self._state_path(), {
                "jira": self.s.jira_base,
                "confluence": self.s.confluence_base,
                "bitbucket": self.s.bitbucket_base,
            })
        return self._sso_store

    def _state_path(self):
        """세션 파일 절대 경로 (상대면 APP_ROOT 기준 — run.py 의 존재검사와 일치)."""
        from pathlib import Path
        from app.infra.settings import APP_ROOT
        p = Path(self.s.jira_state_path)
        return str(p if p.is_absolute() else APP_ROOT / p)

    def needs_login(self):
        """지금 로그인이 필요한가 (mock/local 은 항상 False).

        ★ **파일 존재만 보면 안 된다.** 예전엔 '저장된 세션 파일이 하나라도 있나' 만 봤는데,
          prod 첫 기동의 대부분은 **파일은 있고 쿠키만 만료된** 상태다. 그때 이 함수가
          False 를 주면 /api/status 가 '인증됨' 이라고 답하고, 프론트의 인증 감시자가
          그걸 보고 **거짓 auth-ok** 를 쏜 뒤 감시를 멈춘다 → 진짜 로그인이 끝나도
          아무도 화면에 알려 주지 않아 사용자가 수동 새로고침을 해야 했다(리포트된 버그).
          그래서 '호출이 실제로 실패해 죽은 것으로 확인된' 상태를 함께 본다.
        """
        if self.env != "prod":
            return False
        if getattr(self, "_session_dead", False):
            return True
        return not self.sso_store().any_exists()

    def reset_provider(self):
        """세션 갱신 후 다음 호출 때 새 세션으로 provider 를 재생성하도록 초기화."""
        # Detach under the same lock used by rolling-cookie persistence.  A snapshot captured from
        # the old context can no longer pass the object/generation fence after this point.
        with self._provider_lock:
            old = self._provider
            self._provider = None
            self._provider_built = False
            self._provider_generation += 1
            attempt = self._provider_startup
            self._provider_startup = None
            self._provider_startup_failure = None
            if attempt is not None and not attempt[1].done():
                attempt[1].set_result(_ProviderStartupFailure(
                    UpstreamBusy, "인증 상태가 갱신되었습니다. 다시 시도해 주세요."))
            self._session_state_persist_at = 0.0
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        # 로그인 완료 전에 캐시한 proactive probe의 needLogin 결과를 다시 내보내지 않는다.
        self._auth_probe_result = None
        self._auth_probe_at = 0.0
        self._renew_at.clear()
        self._renew_results.clear()
        # 새 세션으로 갈아끼우는 참이다 — '죽었다' 표시도 함께 지운다(다시 실패하면 다시 선다).
        self.mark_session_alive()
        # 세션 사용자 캐시도 함께 버린다. 안 그러면 로그인 직후에도 옛 판정(빈 사용자)이
        # TTL 동안 남아 매니저 여부·본인 댓글 판정이 계속 틀린다.
        try:
            self.cache.invalidate(f"myself:{self.env}")
        except Exception:
            pass

    def login(self, timeout=300):
        """[prod] 설치된 Chrome 을 띄워 SSO 로그인(폴링 감지) 후 세션 저장. 성공 시 provider 재설정."""
        if self.env != "prod":
            return True
        from app.auth.sso_session import login_wait
        # Jira 만 다시 로그인 — 저장은 jira 파일에만 되므로 Confluence/Bitbucket 세션은 그대로 산다.
        ok = login_wait(self.s.jira_base, self.sso_store(), service="jira", timeout=timeout)
        if ok:
            self.reset_provider()
        return ok

    def _resolve(self, epic_key):
        """epic 키 그대로 (wbs_config 가 실 티켓 DL-xxxx 사용 — 논리 id 매핑 없음)."""
        return epic_key

    # ── 티켓 단위 캐시 레이어 (모든 이슈/하위이슈를 key 단위로 캐싱) ──
    #: prod 에 **없는 커스텀 필드**. 인스턴스마다 필드 id 가 달라, config 에 잘못 적힌 값을
    #: fields= 로 요청하면 Jira 가 "field 'customfield_X' does not exist" 로 **400** 을 내고
    #: 그 이슈/검색 조회가 통째로 실패한다(로그 폭주·화면 빈 채로). 한 번 걸리면 그 필드를
    #: 여기 담아 두고 다음부터 요청에서 뺀다 — 나머지 필드는 정상적으로 온다.
    _bad_fields = None

    #: 목록/롤업/워크로드/VIT 어디에서도 안 읽는 **무거운 필드**. 이것만 빼면 페이로드가 확 준다
    #: (description 이 압도적으로 크다). 이 셋은 티켓 **다이얼로그**에서만 쓰는데, 다이얼로그는
    #: 별도 경로로 각각 받는다: 본문=issueview(renderedFields), 관련=issuelinks, 첨부=attachment
    #: (모두 get_issue/전용 조회). 그래서 목록 검색에선 안전하게 뺀다.
    _HEAVY_FIELDS = frozenset({"description", "issuelinks", "attachment"})

    def _issue_fields(self, light=False):
        base = ["summary", "description", "issuetype", "status", "assignee", "reporter",
                "components", "created", "duedate", "resolutiondate", "updated", "labels",
                "parent", "subtasks", "timespent", "issuelinks", "attachment",
                "priority",                     # '내 Task' 정렬 축
                self.s.sp_field_id, self.s.epic_link_field_id, self.s.epic_name_field_id]
        bad = self._bad_fields or set()
        drop = (bad | self._HEAVY_FIELDS) if light else bad
        return ",".join(f for f in base if f and f not in drop)

    _FIELD_ERR = re.compile(r"field '([^']+)' does not exist|'([^']+)'.*cannot be set", re.I)

    @staticmethod
    def _looks_anonymous(data):
        """응답이 **익명(비인증) 상태**를 가리키는가. Jira DC 는 세션이 없으면 401 대신
        200 + "... cannot be viewed by anonymous user" 로 답할 때가 있다 — 그걸 '없는 필드'
        로 오해하면 멀쩡한 필드를 빼 버리고, 진짜 원인(세션 끊김)을 놓친다."""
        if not isinstance(data, dict):
            return False
        blob = " ".join(data.get("errorMessages") or [])
        for v in (data.get("errors") or {}).values():
            blob += " " + str(v)
        return "anonymous" in blob.lower()

    def _note_bad_field(self, data):
        """검색/이슈 응답이 '없는 필드' 에러면 그 필드를 기억한다 → 다음 요청에서 뺀다.
        새로 알게 됐으면 True(호출부가 재시도)."""
        if not isinstance(data, dict):
            return False
        # 익명(세션 끊김)으로 필드가 안 보이는 것을 '없는 필드' 로 착각하면 안 된다 — 그건
        # 필드 문제가 아니라 인증 문제다(아래 조회 경로가 SessionExpired 로 올려 재인증한다).
        if self._looks_anonymous(data):
            return False
        msgs = " ".join(data.get("errorMessages") or [])
        for k, v in (data.get("errors") or {}).items():
            msgs += " " + str(v)
        found = set()
        for m in self._FIELD_ERR.finditer(msgs):
            f = m.group(1) or m.group(2)
            if f and f.startswith("customfield_"):
                found.add(f)
        if not found:
            return False
        if self._bad_fields is None:
            self._bad_fields = set()
        new = found - self._bad_fields
        if new:
            self._bad_fields |= new
            self._log_once("badfield", f"[fields] 없는 커스텀 필드 제외: {sorted(new)}")
            return True
        return False

    #: 같은 로그를 초당 몇 번씩 찍지 않게 — prod 는 상류가 단일 큐라 같은 실패가 연달아 온다.
    _log_seen = None

    def _log_once(self, key, msg, every=30.0):
        import time as _t
        if self._log_seen is None:
            self._log_seen = {}
        now = _t.monotonic()
        last = self._log_seen.get(key, 0)
        if now - last < every:
            return
        self._log_seen[key] = now
        print(msg, file=sys.stderr, flush=True)

    def get_issue(self, key, *, strict=False):
        """단일 티켓 원본(fields 포함) — `issue:{env}:{key}` 로 티켓 단위 캐시.

        ``strict`` keeps fresh hits but does not turn an expired issue into an apparently fresh
        derived relationship after an auth/transport failure.  It is reserved for cache producers
        such as ancestry; ordinary detail views retain stale-offline resilience.
        """
        ck = f"issue:{self.env}:{key}"

        def fetch():
            d = self.provider.get_json(f"/rest/api/2/issue/{key}",
                                       params={"fields": self._issue_fields()})
            if self._looks_anonymous(d):
                # 세션이 익명이 됐다 — 필드가 아니라 인증 문제다. 재인증이 돌게 올린다.
                raise SessionExpired("익명 응답 — 세션 끊김(재인증 필요).")
            if self._note_bad_field(d):
                d = self.provider.get_json(f"/rest/api/2/issue/{key}",
                                           params={"fields": self._issue_fields()})
            return d

        getter = self.cache.get_or_set_strict if strict else self.cache.get_or_set
        data, _ = getter(ck, self.s.cache_ttl_seconds, fetch)
        return data

    def _cached_issues(self, keys, *, light=False):
        """Read eligible issue projections together, preserving newest-source precedence."""
        return {key: entry[0] for key, entry in self._cached_issue_entries(keys, light=light).items()}

    def _cached_issue_entries(self, keys, *, light=False):
        """Keep the selected payload together with its atomically captured source and key."""
        keys = list(dict.fromkeys(key for key in keys if key))
        prefixes = ("issue", "issueL") if light else ("issue",)
        candidates = self.cache.get_many_with_metadata(
            [f"{prefix}:{self.env}:{key}" for key in keys for prefix in prefixes])
        found = {}
        for key in keys:
            full = candidates.get(f"issue:{self.env}:{key}")
            small = candidates.get(f"issueL:{self.env}:{key}") if light else None
            if (full is not None and (light or full[0] is not None)
                    and (small is None or full[1]["fetchedAt"] >= small[1]["fetchedAt"])):
                found[key] = (*full, f"issue:{self.env}:{key}")
            elif small is not None:
                found[key] = (*small, f"issueL:{self.env}:{key}")
        return found

    def get_issue_light(self, key, *, strict=False):
        """단일 티켓 — **경량 필드만**(무거운 description·issuelinks·attachment 제외).

        뱃지·형제·자식키처럼 가벼운 정보만 필요할 때 쓴다. **포함관계 + 최신성**으로 캐시를 고른다:
        전체(issue:)는 경량의 상위집합이라 내용은 늘 충분하므로, 전체·경량 중 **TTL 이내이면서 더
        최근에 받아온 쪽**을 쓴다(전체가 더 최신이면 전체, 경량이 더 최신이면 경량). 둘 다 만료/없으면
        경량으로 받아 issueL 에 담는다(전체 캐시와 분리 — 관련/첨부가 이걸 읽고 깨지지 않게)."""
        ck = f"issueL:{self.env}:{key}"
        cached = self._cached_issues([key], light=True)
        if key in cached:
            return cached[key]
        # 그 외(경량이 더 최신이거나 전체가 만료) → issueL 경유(SWR). 만료면 여기서 경량 조회.

        def fetch():
            d = self.provider.get_json(f"/rest/api/2/issue/{key}",
                                       params={"fields": self._issue_fields(light=True)})
            if self._looks_anonymous(d):
                raise SessionExpired("익명 응답 — 세션 끊김(재인증 필요).")
            if self._note_bad_field(d):
                d = self.provider.get_json(f"/rest/api/2/issue/{key}",
                                           params={"fields": self._issue_fields(light=True)})
            return d

        getter = self.cache.get_or_set_strict if strict else self.cache.get_or_set
        data, _ = getter(ck, self.s.cache_ttl_seconds, fetch)
        return data

    ISSUE_BATCH = 50                  # JQL "key in (...)" 한 번에 담을 최대 개수

    # TTL expiry or successful writes trigger revalidation; fresh display data is reusable.
    REVALIDATE_PREFIXES = ()  # successful writes invalidate; fresh reads need no upstream request

    #: 요청 한 건이 도는 동안의 '못 가져온 개수'(스레드별)
    _miss = threading.local()

    def _wire_cache(self):
        """캐시에 '항상 재검증' 규칙과 스케줄러를 물린다. 호출부를 안 건드리려고 여기 한 곳에서."""
        self.cache.always_revalidate = self.REVALIDATE_PREFIXES
        self.cache.revalidator = self._refresh_bg
        self.cache.skip_producer = self.upstream_down
        # Cache producers include Confluence and best-effort aggregates.  Their success proves
        # transport recovery only; Jira auth is cleared exclusively by a direct /myself or login.
        self.cache.on_upstream_ok = self.mark_transport_ok

    # ── 못 가져온 것 세기 ──────────────────────────────────────────────
    # 트리·목록 조립은 티켓을 하나씩 받아 붙이는데, 그중 몇 개가 실패해도 조립은 계속된다
    # (하나 못 받았다고 화면 전체를 죽일 이유는 없다). 문제는 **그 사실이 사라진다**는 것이다 —
    # 화면에는 '하위 티켓 없음' 으로 뜨고, 보는 사람은 진짜 없는 줄 안다.
    # 그래서 요청 하나가 도는 동안 실패 건수를 세어 두고, 라우트가 응답에 실어 보낸다.
    # 스레드별로 센다 — FastAPI 동기 라우트는 스레드풀에서 돌아 요청끼리 섞이면 안 된다.
    def miss_begin(self):
        self._miss.n = 0

    def miss_add(self, n=1):
        self._miss.n = getattr(self._miss, "n", 0) + n

    def miss_count(self):
        return getattr(self._miss, "n", 0)

    def _complete_result(self, producer):
        before = self.miss_count()
        value = producer()
        if self.miss_count() > before:
            raise _UncacheablePartial(value)
        return value

    def _swr(self, key, producer):
        """stale-while-revalidate — 만료돼도 남은 값이 있으면 **즉시** 주고 뒤에서 갱신.

        재방문 체감 대기를 없애는 게 목적이다. 갱신은 워커 1개로, 상류 호출은
        백그라운드 우선순위(사용자 요청이 항상 앞지름)로 돈다 — prod 는 상류가
        단일 큐라 이걸 안 하면 갱신이 사용자 조회를 밀어낸다.
        같은 키의 갱신이 이미 돌고 있으면 새로 띄우지 않는다.
        """
        try:
            value, _how = self.cache.get_or_set_swr(
                key, self.s.cache_ttl_seconds, lambda: self._complete_result(producer), self._refresh_bg)
        except _UncacheablePartial as exc:
            return exc.value
        return value

    def _refresh_bg(self, key, ttl, producer):
        fence = self.cache.fence()

        def refresh():
            with background_upstream():
                if self.cache.fence() == fence and self.cache.get(key) is None:
                    self.cache.refresh(key, ttl, producer)

        self._submit_bg(key, refresh)

    def _deferred_timeline_part(self, key, producer):
        value = self.cache.get(key)
        if value is not None:
            return value
        stale = self.cache.get_stale(key)
        scope = (self.cache.fence(), self._provider_generation)
        unbuilt = not self._provider_built
        auth_epoch = getattr(self, "_auth_proof_epoch", 0)
        now = time.monotonic()
        with self._bg_lock:
            failure = self._timeline_failures.get(key)
            if failure and (failure[0] <= now or failure[1] != scope
                            or (failure[2] == "auth" and failure[4] != auth_epoch)):
                self._timeline_failures.pop(key, None)
                failure = None
        if failure:
            if stale is not None:
                return stale
            kind, status = failure[2:4]
            message = "타임라인 조회에 실패했습니다. 잠시 후 다시 시도해 주세요."
            if kind == "auth":
                raise SessionExpired(message)
            if kind == "permission":
                raise PermissionDenied("timeline")
            if kind == "status":
                raise UpstreamError(status, "timeline")
            if kind == "busy":
                raise UpstreamBusy(message)
            raise UpstreamUnavailable(message)

        def guarded():
            try:
                value = producer()
            except Exception as exc:
                status = getattr(exc, "status", None)
                kind = ("permission" if isinstance(exc, (PermissionDenied, PermissionError)) else
                        "status" if isinstance(exc, UpstreamError) else
                        "auth" if isinstance(exc, SessionExpired) else
                        "busy" if isinstance(exc, UpstreamBusy) else "transport")
                if kind == "status" and status == 401:
                    kind = "auth"
                failure_scope = scope
                # A first lazy provider publication is not a login/reset. Keep
                # its failure cooldown, but never adopt a later reset's scope.
                if (unbuilt and self._provider_built
                        and self._provider_generation == scope[1] + 1):
                    failure_scope = (scope[0], self._provider_generation)
                with self._bg_lock:
                    # A long UI wait must not resubmit an already failed Jira lookup on every poll.
                    if len(self._timeline_failures) >= 128:
                        self._timeline_failures.pop(next(iter(self._timeline_failures)))
                    self._timeline_failures[key] = (time.monotonic() + 30, failure_scope, kind, status, auth_epoch)
                raise
            with self._bg_lock:
                self._timeline_failures.pop(key, None)
            return value

        self._refresh_bg(key, self.s.cache_ttl_seconds, guarded)
        return stale

    def _submit_bg(self, key, producer):
        """One bounded, deduplicated queue shared by SWR and post-write refresh."""
        self._ensure_bg()
        with self._bg_lock:
            if key in self._bg_inflight or len(self._bg_inflight) >= self.SWR_MAX_PENDING:
                # Retain stale data and let a later read retry instead of growing
                # the executor's unbounded queue with distinct cache keys.
                return
            self._bg_inflight.add(key)

        def job():
            try:
                resource_pressure.check()
                producer()
            except Exception:
                pass                     # 갱신 실패는 조용히 — stale 값이 계속 쓰인다
            finally:
                with self._bg_lock:
                    self._bg_inflight.discard(key)

        try:
            self._bg_pool.submit(job)
        except Exception:
            # Refresh is best effort. Failed submission must neither fail the
            # stale read nor permanently consume this key's refresh admission.
            with self._bg_lock:
                self._bg_inflight.discard(key)

    def _ensure_bg(self):
        """백그라운드 갱신 자원 — 워커 1개(직렬 상류를 더 붐비게 하지 않는다)."""
        with self._bg_lock:
            if self._bg_pool is None:
                self._bg_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="swr")

    # ── '내 Task' 용 얇은 조회 헬퍼 (app/mytasks.py 가 쓴다) ──
    def search_issues(self, jql, max_results=200, cache_key=None):
        """JQL → 원본 이슈 리스트(캐시 write-through). 기본은 목록을 캐시하지 않는다 —
        담당/마감이 자주 바뀌는 화면이라 낡은 목록이 더 해롭다.
        단 **cache_key 를 주면 목록도 캐시**한다: 내 Task 의 사람별 분할 질의처럼
        `assignee in (…) OR reporter in (…)` 를 **사람 하나치**로 쪼갠 것은 모듈이 겹치면
        그대로 재사용되므로 캐시 가치가 크다(담당/상태 변경 시 'mt:' 프리픽스째 무효화한다)."""
        return self._search(jql, cache_key=cache_key, max_results=max_results)

    @budgeted_query
    def iter_search_issue_chunks(self, jql, fields=None, light=True, *, strategy="auto", max_parts=64):
        """Yield cached logical memberships as bounded physical request groups complete.

        Switching filters keeps completed memberships and issue rows. Serial providers submit
        one group at a time; arbitrary OR queries remain opaque unless all leaves are already warm.
        """
        requested_fields = fields
        if isinstance(requested_fields, (list, tuple, set)):
            requested_fields = ",".join(
                str(value) for value in requested_fields if str(value).strip())
        requested_fields = (requested_fields or self._issue_fields(light=light)).strip()
        def failure(exc):
            message = str(exc or "Jira 검색 실패")
            lowered = message.lower()
            if (isinstance(exc, PermissionError)
                    or re.search(r"(?:http\s*)?403\b|forbidden|permission denied|not permitted",
                                 lowered)):
                kind = "permission"
            elif (isinstance(exc, SessionExpired)
                  or re.search(r"(?:http\s*)?401\b|login|required|session|anonymous|인증|로그인",
                               lowered)):
                kind = "auth"
            else:
                kind = "other"
            return {"kind": kind, "message": message}

        try:
            compiled = self._compile_jql(jql, strategy=strategy)
        except JqlUnsupported:
            try:
                issues = self._legacy_search(
                    jql, cache_key=None, max_results=self.JQL_BOOTSTRAP_RESULT_LIMIT,
                    light=light)
            except Exception as exc:
                yield {
                    "leaf": jql, "leafIndex": 0, "leafTotal": 1,
                    "issues": [], "combined": [], "fallback": True,
                    "error": failure(exc),
                }
                return
            yield {
                "leaf": jql, "leafIndex": 0, "leafTotal": 1,
                "issues": issues, "combined": issues, "fallback": True,
            }
            return
        except Exception as exc:
            yield {
                "leaf": jql, "leafIndex": 0, "leafTotal": 1,
                "issues": [], "combined": [], "fallback": False,
                "error": failure(exc),
            }
            return

        plan, execution_fields = execution_plan(
            self, compiled, fields_with_order(requested_fields, compiled.order), light, strategy, max_parts)
        groups = plan.groups
        generation = self._jql_generation()
        projection = self._projection_signature(execution_fields, light)
        combined = {}
        fence, failed = self.cache.fence(), False
        coalesce_cached = all(self._jql_leaf_cache_ready(
            member.leaf, execution_fields, light, generation, projection, selector_fields(group))
            for group in groups for member in group)
        with observed_reads(self._iter_jql_groups, groups, execution_fields, light,
                            generation, projection) as (results, sources):
            for group, result, error in results:
                failed = failed or bool(error)
                rows = [] if error else self._combine_jql_rows(
                    [part_rows for _members, part_rows in result], compiled.order)
                for issue in rows:
                    if issue.get("key"):
                        combined[issue["key"]] = issue
                chunk = {
                    "leaf": group_query(group), "leafIndex": group[0].index,
                    "leafTotal": len(compiled.leaves), "issues": rows,
                    "combined": sort_issues(combined.values(), compiled.order),
                    "fallback": False, "coalesceCached": coalesce_cached,
                    "execution": {**plan.diagnostics(), **current_budget().diagnostics()},
                }
                if len(group) > 1:
                    chunk["completedLeaves"] = [member.leaf for member in group]
                elif group[0].whole:
                    chunk["completedLeaves"] = list(compiled.leaves)
                if error:
                    chunk["error"] = failure(error)
                yield chunk
        if not failed:
            metadata = reduce_read_metadata(sources, source_selection="all")
            self._publish_jql_union(compiled, combined.values(), generation, metadata, fence)

    def _iter_jql_groups(self, groups, fields, light, generation, projection):
        def execute(group):
            try:
                with projection_scope(group):
                    return group, self._execute_jql_group(group, fields, light, generation, projection), None
            except Exception as exc:
                return group, None, exc
        pending = []
        for group in groups:
            ready = tuple(member for member in group if self._jql_leaf_cache_ready(
                member.leaf, fields, light, generation, projection, selector_fields(group)))
            if ready:
                yield execute(ready)
            remaining = tuple(member for member in group if member not in ready)
            if remaining:
                pending.append(remaining)
        try:
            hydrate_pending(self, pending, fields, light, generation, projection)
        except Exception as exc:
            for group in pending:
                yield group, None, exc
            return
        yield from self._query_scheduler.run_bounded(
            pending, execute, parallel_capable=getattr(self.provider, "supports_parallel", False))

    def _execute_jql_group(self, group, fields, light, generation, projection):
        if len(group) == 1:
            member = group[0]
            return [(group, self._cached_jql_leaf(member.leaf, member.fields, fields, light,
                                                 generation, projection, result_limit=(
                    self.JQL_BOOTSTRAP_RESULT_LIMIT if member.whole else None)).issues)]
        opaque = any(not member.family for member in group)
        # Opaque ORs may reuse a fully warm set of existing logical memberships, but a cold
        # arbitrary query is never expanded into speculative requests.
        if opaque and not all(self.cache.get(self._jql_leaf_key(m.leaf)[2]) is not None for m in group):
            dependencies = tuple(sorted({field for member in group for field in member.fields}))
            return [(group, self._cached_jql_leaf(group_query(group), dependencies, fields, light,
                                                 generation, projection,
                                                 result_limit=self.JQL_BOOTSTRAP_RESULT_LIMIT).issues)]
        with ExitStack() as locks:
            for key in sorted({self._jql_leaf_key(member.leaf)[2] for member in group}):
                locks.enter_context(self._jql_lock(key))
            fence = self.cache.fence()
            if generation != self._jql_generation():
                raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
            complete, missing = [], []
            for member in group:
                _epoch, digest, member_key = self._jql_leaf_key(member.leaf)
                entry = self.cache.get_with_metadata(member_key)
                if entry is not None and isinstance(entry[0], list):
                    keys, source = entry
                    opaque_key = self._jql_opaque_key(generation, projection, digest, source)
                    scoped = self.cache.get(opaque_key) if opaque_key else None
                    rows = scoped if isinstance(scoped, list) else self._hydrate_jql_leaf_rows(
                        keys, fields, light, generation, projection)
                    complete.append(((member,), rows))
                else:
                    missing.append(member)
            if not missing:
                return complete
            missing = tuple(missing)
            query = group_query(missing)
            dependencies = tuple(sorted({field for member in missing for field in member.fields}))
            if len(missing) == 1:
                fetched_at = time.time()
                rows = self._fetch_jql_leaf(query, fields, light)
                upstream_validated = True
            else:
                captured = self._cached_jql_leaf(query, dependencies, fields, light, generation, projection,
                    result_limit=max(self.JQL_BOOTSTRAP_RESULT_LIMIT, len(missing) * self.JQL_LEAF_RESULT_LIMIT))
                rows, source = captured
                fetched_at = source.get("fetchedAt")
                upstream_validated = bool(source.get("upstreamValidated"))
            if self.cache.fence() != fence or generation != self._jql_generation():
                raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
            verified = {badge.get("username") for member in missing
                        if isinstance(badge := self.cache.get(
                            f"userbadge:{self.env}:{member.value.lower()}"), dict)}
            partitions = partition_rows(missing, rows, verified)
            if partitions is None or fetched_at is None:
                return complete + [(missing, rows)]
            if len(missing) == 1:
                self._store_jql_rows(rows, generation, projection, fields,
                                     fetched_at=fetched_at, fence=fence)
            unproven = []
            for member, subset in zip(missing, partitions):
                if subset is None:
                    unproven.append(member)
                    continue
                epoch, digest, key = self._jql_leaf_key(member.leaf)
                keys = [row["key"] for row in subset if row.get("key")]
                self._register_jql_leaf_indexes(key, digest, epoch, keys, member.fields)
                if not self.cache.set_if_fence(key, keys, self.s.cache_ttl_seconds, fence,
                                               fetched_at=fetched_at, upstream_validated=upstream_validated):
                    raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
                complete.append(((member,), subset))
            if unproven:
                complete.append((tuple(unproven), rows))
            return complete

    def _jql_epoch_namespace(self):
        return self._jql_policy.epoch_namespace()

    def _jql_generation(self):
        return self._jql_policy.generation()

    def _jql_leaf_generation(self):
        return self._jql_policy.leaf_generation()

    def _jql_user_context(self):
        """Opaque cache partition for Jira permission/current-user context."""
        return self._jql_policy.user_context()

    def advance_jql_generation(self):
        """Invalidate every normalized leaf and snapshot after an explicit global refresh."""
        return self._jql_policy.advance_generation()

    def _jql_index_prefix(self, kind, leaf_generation, value):
        return self._jql_policy.index_prefix(kind, leaf_generation, value)

    @staticmethod
    def _jql_changed_predicate_fields(events, epic_link_field_id=None):
        return changed_predicate_fields(events, epic_link_field_id)

    def _apply_mutation_events(self, events):
        """Invalidate aggregates, affected JQL leaves, and one immutable snapshot generation."""
        return self._jql_policy.apply_mutation_events(events)

    def _record_mutation(self, event: MutationEvent):
        return self._jql_policy.record_mutation(event)

    def _mutation_batch_scope(self):
        return self._jql_policy.mutation_batch_scope()

    def _compile_jql(self, jql, *, now=None, strategy="auto"):
        if not isinstance(strategy, str) or strategy not in {"auto", "off", "people", "full"}:
            raise ValueError("strategy must be auto, off, people or full")
        raw = str(jql or "")
        needs_user = bool(re.search(
            r"\bcurrentUser\s*\(|\b(?:start|end)Of(?:Day|Week|Month|Year)\s*\(|"
            r"(?<![A-Za-z0-9_])[+-]\d+[mhdw](?![A-Za-z0-9_])", raw, re.I))
        user = self.current_user() if needs_user else {}
        options = dict(user_id=(user or {}).get("id") or "",
                       timezone_name=(user or {}).get("timezone") or "Asia/Seoul",
                       ttl_seconds=self.s.cache_ttl_seconds, now=now)
        try:
            return compile_jql(raw, decompose=strategy != "off", **options)
        except JqlExpansionLimit:
            return compile_jql(raw, decompose=False, **options)

    def _projection_signature(self, fields, light):
        normalized = ",".join(sorted(
            {part.strip().lower() for part in str(fields or "").split(",") if part.strip()}))
        context = self._jql_user_context()
        identity = f"{context}\n{int(bool(light))}\n{normalized}"
        if is_body_projection(normalized):
            identity += "\nbody-bounded-v1"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]

    def _projection_covers_issue_cache(self, fields, light):
        """Whether a search row is complete enough for the shared issue/issueL cache.

        JQL snapshots are projection-scoped, but ``issueL`` is the canonical light-ticket cache.
        Writing an agent/search projection such as ``summary,status`` into it makes later WBS and
        relationship reads believe omitted ``subtasks``/parent fields are genuinely empty.
        """
        raw = str(fields or "").strip()
        if raw.lower() in {"*all", "*navigable"}:
            return True
        supplied = {part.strip().lower() for part in raw.split(",") if part.strip()}
        required = {
            part.strip().lower()
            for part in self._issue_fields(light=light).split(",")
            if part.strip()
        }
        return required.issubset(supplied)

    def _jql_lock(self, key):
        with self._jql_lock_guard:
            lock = self._jql_locks.get(key)
            if lock is None:
                # Bound the process-only single-flight registry. Cache keys remain authoritative.
                if len(self._jql_locks) > 2048:
                    self._jql_locks.clear()
                lock = self._jql_locks[key] = threading.Lock()
            return lock

    def _fetch_exhaustive_jql(self, query, fields, light, result_limit):
        issues, start, expected_total = [], 0, None
        body_projection, aggregate_bytes = is_body_projection(fields), 2
        fence = self.cache.fence()
        collected = time.time()
        while True:
            page = self._legacy_search_issues_page(
                query, start_at=start, max_results=100, fields=fields, light=light,
                write_through=False)
            total = page.get("total")
            if total is not None:
                total = int(total)
                if expected_total is not None and total != expected_total:
                    raise ValueError("Jira 검색 중 전체 건수가 변경되었습니다. 다시 조회하세요.")
                expected_total = total
                if expected_total > result_limit:
                    raise JqlUnsupported(
                        f"JQL 결과가 안전 한도 {result_limit}건을 초과했습니다.")
            batch = page.get("issues") or []
            if body_projection:
                for row in batch:
                    aggregate_bytes += encoded_size(row) + 1
                    if aggregate_bytes > self.JQL_BODY_AGGREGATE_LIMIT:
                        raise ValueError("Description query exceeds 32 MiB. Use paged description search or fewer keys.")
            issues.extend(batch)
            if len(issues) > result_limit:
                raise JqlUnsupported(
                    f"JQL 결과가 안전 한도 {result_limit}건을 초과했습니다.")
            if not page.get("hasMore"):
                break
            next_start = page.get("nextStartAt")
            if next_start is None or int(next_start) <= start:
                raise ValueError("Jira 검색 pagination이 앞으로 진행하지 않습니다.")
            start = int(next_start)
        if expected_total is not None and len(issues) != expected_total:
            raise ValueError("Jira leaf 검색 결과가 불완전합니다.")
        issue_keys = [(issue or {}).get("key") for issue in issues]
        if any(not key for key in issue_keys) or len(set(issue_keys)) != len(issue_keys):
            raise ValueError("Jira 검색 결과에 누락되거나 중복된 issue key가 있습니다.")
        if self._projection_covers_issue_cache(fields, light):
            pfx = "issueL" if light else "issue"
            # An incomplete response can still provide a usable query result, but it must not
            # replace a complete canonical ticket. Null identities are valid; omitted standard
            # fields are not. Optional instance-specific custom fields may legitimately be absent.
            canonical = [(f"{pfx}:{self.env}:{issue['key']}", issue) for issue in issues
                         if (issue or {}).get("key") and row_projection_complete(issue, fields)]
            memberships = []
            for _key, issue in canonical:
                children = self._known_subtask_keys(issue)
                if children is not None:
                    memberships.append((self._direct_child_cache_key(issue["key"]), children))
            # These rows came from this complete upstream result, not a cached projection copy.
            # Publish their known memberships at the same original age/fence in one transaction.
            self.cache.set_many_if_fence(
                canonical + memberships, self.s.cache_ttl_seconds, fence, fetched_at=collected,
                preserve_newer_keys={key for key, _children in memberships}, revalidate_equal_preserved=True)
        return issues

    def _fetch_jql_leaf(self, leaf, fields, light):
        query = ((leaf + " ") if leaf else "") + "ORDER BY key ASC"
        return self._fetch_exhaustive_jql(
            query, fields, light, self.JQL_LEAF_RESULT_LIMIT)

    def _jql_row_key(self, generation, projection, issue_key):
        return (f"jqlrow:v{self.JQL_CACHE_VERSION}:{self.env}:g{generation}:"
                f"{projection}:{issue_key}")

    def _store_jql_rows(self, issues, generation, projection, fields=None, *, fetched_at=None,
                        fence=None, upstream_validated=True):
        fence = self.cache.fence() if fence is None else fence
        ttl = max(int(self.s.cache_ttl_seconds), self.JQL_SNAPSHOT_TTL)
        self.cache.set_many_if_fence(
            ((self._jql_row_key(generation, projection, (issue or {}).get("key")), issue)
             for issue in issues if (issue or {}).get("key")
             and row_projection_complete(issue, fields)),
            ttl, fence, fetched_at=fetched_at, upstream_validated=upstream_validated)

    def _load_jql_rows(self, issue_keys, generation, projection):
        cache_keys = [self._jql_row_key(generation, projection, key) for key in issue_keys]
        found = self.cache.get_many(cache_keys)
        rows = []
        for issue_key, cache_key in zip(issue_keys, cache_keys):
            row = found.get(cache_key)
            if isinstance(row, dict) and row.get("key") == issue_key:
                rows.append(row)
        if len(rows) != len(issue_keys):
            raise ValueError("JQL snapshot의 issue row가 만료되었습니다. 첫 페이지부터 다시 조회하세요.")
        return rows

    def _jql_leaf_key(self, leaf):
        leaf_generation = self._jql_leaf_generation()
        context = self._jql_user_context()
        digest = hashlib.sha256(f"{context}\n{leaf}".encode("utf-8")).hexdigest()
        key = (f"jqlleaf:v{self.JQL_CACHE_VERSION}:{self.env}:"
               f"e{leaf_generation}:{digest}")
        return leaf_generation, digest, key

    def _register_jql_leaf_indexes(self, key, digest, leaf_generation,
                                   issue_keys, predicate_fields):
        """Persist issue/field-to-leaf edges for selective invalidation."""
        fence = self.cache.fence()
        ttl = self.s.cache_ttl_seconds
        rows = []
        for issue_key in issue_keys:
            if issue_key:
                rows.append((self._jql_index_prefix(
                    "issue", leaf_generation, issue_key) + digest, key))
        for field in (predicate_fields or ("*",)):
            if field:
                rows.append((self._jql_index_prefix(
                    "field", leaf_generation, field) + digest, key))
        self.cache.set_many_if_fence(rows, ttl, fence)

    def _resolve_cached_jql_rows(self, issue_keys, fields, light, generation, projection,
                                 required=()):
        """Resolve rows and their atomic provenance without fetching or publishing data."""
        issue_keys = list(issue_keys or ())
        cache_keys = [self._jql_row_key(generation, projection, key) for key in issue_keys]
        cached_rows = self.cache.get_many_with_metadata(cache_keys)
        by_key, sources = {}, {}

        def accept(issue_key, entry):
            if entry is None:
                return False
            row, source = entry
            if (isinstance(row, dict) and row.get("key") == issue_key
                    and row_projection_complete(row, fields, required)):
                by_key[issue_key], sources[issue_key] = row, source
                return True
            return False

        for issue_key, cache_key in zip(issue_keys, cache_keys):
            accept(issue_key, cached_rows.get(cache_key))

        missing = [key for key in issue_keys if key not in by_key]
        if missing and self._projection_covers_issue_cache(fields, light):
            full = self.cache.get_many_with_metadata(f"issue:{self.env}:{key}" for key in missing)
            light_rows = self.cache.get_many_with_metadata(
                f"issueL:{self.env}:{key}" for key in missing) if light else {}
            for issue_key in missing:
                if not accept(issue_key, full.get(f"issue:{self.env}:{issue_key}")) and light:
                    accept(issue_key, light_rows.get(f"issueL:{self.env}:{issue_key}"))
            missing = [key for key in issue_keys if key not in by_key]
        return by_key, missing, sources

    def _hydrate_jql_leaf_rows(self, issue_keys, fields, light, generation, projection):
        """Hydrate stable leaf IDs, preserving each reused row's original collection age."""
        issue_keys = list(issue_keys or ())
        fence = self.cache.fence()
        by_key, missing, sources = self._resolve_cached_jql_rows(
            issue_keys, fields, light, generation, projection)

        for offset in range(0, len(missing), self.ISSUE_BATCH):
            chunk = missing[offset:offset + self.ISSUE_BATCH]
            query = "key in (%s) ORDER BY key ASC" % ",".join(chunk)
            started = time.time()
            for row in self._fetch_exhaustive_jql(query, fields, light, len(chunk)):
                issue_key = (row or {}).get("key")
                if issue_key:
                    by_key[issue_key] = row
                    sources[issue_key] = {"fetchedAt": started, "upstreamValidated": True}

        rows = [by_key[key] for key in issue_keys if key in by_key]
        if len(rows) != len(issue_keys):
            raise ValueError("JQL leaf issue row를 완전하게 복원하지 못했습니다.")
        if self.cache.fence() != fence or self._jql_generation() != generation:
            raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
        by_source_time = {}
        for row in rows:
            source = sources[row["key"]]
            # The resolver already read this exact generation/projection. Preserve its
            # payload identity; only canonical-cache copies and fresh rows need publishing.
            if source.get("kind") == "jqlrow":
                continue
            by_source_time.setdefault((source["fetchedAt"], bool(source.get("upstreamValidated"))), []).append(row)
        for (fetched_at, validated), source_rows in by_source_time.items():
            self._store_jql_rows(source_rows, generation, projection, fields,
                                 fetched_at=fetched_at, fence=fence, upstream_validated=validated)
        return rows

    def _jql_opaque_key(self, generation, projection, digest, source):
        """Bind query-only rows to the membership that produced them, beyond clock identity."""
        identity = source.get("rowIdentity")
        if identity is None:
            return None
        return (f"jqlopaque:v{self.JQL_CACHE_VERSION}:{self.env}:g{generation}:"
                f"{projection}:{digest}:{source['fetchedAt']}:r{identity}")

    def _cached_jql_leaf(self, leaf, predicate_fields, fields, light,
                         generation, projection, *, result_limit=None):
        leaf_generation, digest, key = self._jql_leaf_key(leaf)
        lock = self._jql_lock(key)
        with lock:
            fence = self.cache.fence()
            fetched_rows = None
            def produce():
                nonlocal fetched_rows
                collected = time.time()
                rows = (self._fetch_jql_leaf(leaf, fields, light) if result_limit is None else
                        self._fetch_exhaustive_jql(leaf + " ORDER BY key ASC", fields, light, result_limit))
                fetched_rows = rows
                self._store_jql_rows(rows, generation, projection, fields,
                                     fetched_at=collected, fence=fence)
                issue_keys = [
                    (row or {}).get("key") for row in rows if (row or {}).get("key")
                ]
                # Register edges before get_or_set publishes the leaf.  A concurrent mutation
                # either sees the edge and evicts the leaf or advances the fence so the leaf cannot
                # be stored; warm hits never rewrite thousands of index rows.
                self._register_jql_leaf_indexes(
                    key, digest, leaf_generation, issue_keys, predicate_fields)
                return issue_keys

            # Reconstructing a broad cached membership may cost more than one whole search.
            # Decide before dispatch; a dynamic budget still protects concurrent cache changes.
            budget = current_budget()
            entry = self.cache.get_with_metadata(key) if budget is not None else None
            existing = entry[0] if entry else None
            force_whole = False
            if isinstance(existing, list):
                opaque_key = self._jql_opaque_key(generation, projection, digest, entry[1])
                scoped = self.cache.get(opaque_key) if opaque_key else None
                _rows, missing, _sources = self._resolve_cached_jql_rows(
                    existing, fields, light, generation, projection)
                queries = ["key in (%s) ORDER BY key ASC" % ",".join(missing[start:start + self.ISSUE_BATCH])
                           for start in range(0, len(missing), self.ISSUE_BATCH)]
                force_whole = not isinstance(scoped, list) and not budget.can_fit(queries)
            with read_scope() as membership_sources:
                issue_keys = (self.cache.refresh(key, self.s.cache_ttl_seconds, produce,
                                                min_fetched_at=float("inf")) if force_whole else
                              self.cache.get_or_set_strict(key, self.s.cache_ttl_seconds, produce)[0])
            for observed in membership_sources:
                note_read(observed)
            if self.cache.fence() != fence:
                raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
            membership_source = next((row for row in reversed(membership_sources)
                                      if row.get("kind") == "jqlleaf"), {})
            source = membership_source.get("fetchedAt")
            opaque_key = self._jql_opaque_key(generation, projection, digest, membership_source)
            scoped = self.cache.get(opaque_key) if fetched_rows is None and opaque_key else None
            rows = fetched_rows if fetched_rows is not None else (
                scoped if isinstance(scoped, list) else self._hydrate_jql_leaf_rows(
                    issue_keys, fields, light, generation, projection))
            if (opaque_key is not None and scoped is None
                    and any(not row_projection_complete(row, fields) for row in rows)):
                # These are usable query results, not complete shared ticket projections.
                self.cache.set_if_fence(opaque_key, rows, self.s.cache_ttl_seconds, fence,
                    fetched_at=source, upstream_validated=bool(membership_source.get("upstreamValidated")))
            return _CachedJqlLeafResult(rows, dict(membership_source))

    def _jql_leaf_cache_ready(self, leaf, fields, light, generation, projection, required=()):
        """Whether membership and every projected row can be read without upstream work.

        Task streaming uses this only as a conservative batching hint.  A false negative merely
        emits more progressive snapshots; a false positive would make a supposedly warm batch
        wait on Jira. Exact query-scoped rows can be replayed as received; otherwise every row
        must be available in its projection cache or a compatible shared issue cache.
        """
        _leaf_generation, digest, key = self._jql_leaf_key(leaf)
        entry = self.cache.get_with_metadata(key)
        if entry is None or not isinstance(entry[0], list):
            return False
        issue_keys, source = entry
        opaque_key = self._jql_opaque_key(generation, projection, digest, source)
        if opaque_key and isinstance(self.cache.get(opaque_key), list):
            return True
        _rows, missing, _sources = self._resolve_cached_jql_rows(
            issue_keys, fields, light, generation, projection, required)
        return not missing

    @staticmethod
    def _combine_jql_rows(rows_by_leaf, order):
        combined = {}
        for rows in rows_by_leaf:
            for issue in rows:
                key = (issue or {}).get("key")
                if key and key not in combined:
                    combined[key] = issue
        return sort_issues(combined.values(), order)

    def _publish_jql_union(self, compiled, rows, generation, metadata, fence):
        """Publish only a complete, still-current union with its captured collection proof."""
        if (self.cache.fence() != fence or generation != self._jql_generation()
                or metadata.get("fetchedAt") is None or metadata.get("compliant") is False):
            return False
        policy = current_read_policy()
        validated = bool(metadata.get("upstreamValidated"))
        if policy.explicit and (not validated if policy.mode == CacheMode.LIVE else
                               time.time() - metadata["fetchedAt"] > policy.max_age_seconds):
            return False
        # The complete union proves this whole query, not arbitrary individual predicates.
        epoch, digest, whole_key = self._jql_leaf_key(compiled.whole_query)
        if self.cache.get(whole_key) is None:
            keys = [row["key"] for row in rows if row.get("key")]
            predicates = tuple(sorted({field for leaf in compiled.leaf_fields for field in leaf}))
            self._register_jql_leaf_indexes(whole_key, digest, epoch, keys, predicates)
            return self.cache.set_if_fence(whole_key, keys, self.s.cache_ttl_seconds, fence,
                fetched_at=metadata["fetchedAt"], upstream_validated=validated)
        return True

    def _build_jql_snapshot(self, compiled, fields, light, generation, projection, context, plan):
        groups = plan.groups
        fence = self.cache.fence()
        rows_by_group = []
        body_projection, aggregate_bytes = is_body_projection(fields), 2
        with read_scope() as sources:
            for _group, result, error in self._iter_jql_groups(groups, fields, light, generation, projection):
                if error:
                    raise error
                for _members, group_rows in result:
                    if body_projection:
                        for row in group_rows:
                            aggregate_bytes += encoded_size(row) + 1
                            if aggregate_bytes > self.JQL_BODY_AGGREGATE_LIMIT:
                                raise ValueError("Description query exceeds 32 MiB. Use paged description search or fewer keys.")
                    rows_by_group.append(group_rows)
        for source in sources:
            note_read(source)
        rows = self._combine_jql_rows(rows_by_group, compiled.order)
        metadata = reduce_read_metadata(sources, source_selection="all")
        if not self._publish_jql_union(compiled, rows, generation, metadata, fence):
            raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
        policy = current_read_policy()
        return {
            "canonical": compiled.canonical,
            "context": context,
            "projection": projection,
            "light": bool(light),
            "generation": generation,
            "issueKeys": [row.get("key") for row in rows if row.get("key")],
            "issues": rows,
            "createdAt": time.time(),
            "cacheMode": policy.mode.value if policy.explicit else None,
            "sourceMetadata": metadata,
            "strategy": plan.requested_strategy,
            "maxParts": plan.max_parts,
            "execution": plan.diagnostics(),
        }

    def _jql_snapshot(self, compiled, fields, light, snapshot_id=None, *, strategy="auto", max_parts=64):
        context = self._jql_user_context()
        validate_max_parts(max_parts)
        groups = plan_groups(compiled, self.s.epic_link_field_id, strategy=strategy)
        # Snapshot identity uses the pre-budget partition, even when execution falls back
        # to one whole query. Frozen rows need no new membership/entity coverage proof.
        fields = partition_fields(fields, groups)
        projection = self._projection_signature(fields, light)
        policy = current_read_policy()
        mode = policy.mode.value if policy.explicit else None

        def read_snapshot(sid):
            key = f"jqlsnap:v{self.JQL_CACHE_VERSION}:{self.env}:{sid}"
            # Cursor lifetime is based on creation, never the requested source max-age.
            # Suppress the storage row's timestamp: the payload dates its actual evidence.
            with read_scope(cache_mode=RequestReadPolicy()):
                entry = self.cache.get_with_metadata(key)
            snapshot = entry[0] if entry else None
            if not isinstance(snapshot, dict):
                raise ValueError("검색 snapshot이 만료되었습니다. 첫 페이지부터 다시 조회하세요.")
            created = snapshot.get("createdAt", entry[1]["fetchedAt"])
            if time.time() > created + self.JQL_SNAPSHOT_TTL:
                raise ValueError("검색 snapshot이 만료되었습니다. 첫 페이지부터 다시 조회하세요.")
            if (snapshot.get("canonical") != compiled.canonical
                    or snapshot.get("context") != context
                    or snapshot.get("projection") != projection
                    or bool(snapshot.get("light")) != bool(light)
                    or snapshot.get("cacheMode") != mode
                    or snapshot.get("strategy", "auto") != strategy
                    or snapshot.get("maxParts", 64) != max_parts):
                raise ValueError("검색 snapshot이 현재 JQL 또는 필드 projection과 일치하지 않습니다.")
            issue_keys = list(snapshot.get("issueKeys") or [])
            hydrated = dict(snapshot)
            # Legacy cursors stored IDs only. New snapshots freeze their rows because shared
            # projection rows can legitimately be refreshed by a later query in the same generation.
            if "issues" not in hydrated:
                hydrated["issues"] = self._load_jql_rows(
                    issue_keys, int(snapshot.get("generation", 0)), projection)
            source = dict(snapshot.get("sourceMetadata") or entry[1], kind="jqlsnap")
            if policy.explicit:
                # A continuation is a frozen result, not another upstream validation.
                upstream = bool((self.cache.metadata(key) or {}).get("upstreamValidated"))
                compliant = upstream if policy.mode == CacheMode.LIVE else (
                    time.time() - source["fetchedAt"] <= policy.max_age_seconds)
                source.update(requestedCacheMode=mode, effectiveCacheMode=mode,
                              maxAgeSeconds=policy.max_age_seconds, compliant=compliant,
                              upstreamValidated=upstream,
                              freshUntil=source["fetchedAt"] + policy.max_age_seconds,
                              state="fresh" if compliant else "stale")
            source["displayUntil"] = created + self.JQL_SNAPSHOT_TTL
            note_read(source)
            hydrated.update(createdAt=created, sourceFetchedAt=source["fetchedAt"],
                            sourceUpstreamValidated=bool(source.get("upstreamValidated")))
            return sid, hydrated

        if snapshot_id:
            return read_snapshot(snapshot_id)
        generation = self._jql_generation()
        identity_text = f"{context}\n{generation}\n{projection}\n{compiled.canonical}"
        if strategy != "auto" or max_parts != 64:
            identity_text += f"\n{strategy}\n{max_parts}"
        if mode is not None:
            identity_text += f"\n{mode}"
        identity = hashlib.sha256(identity_text.encode("utf-8")).hexdigest()[:32]
        key = f"jqlcurrent:v{self.JQL_CACHE_VERSION}:{self.env}:{generation}.{identity}"
        lock = self._jql_lock(key)
        with lock:
            def build():
                fence = self.cache.fence()
                # Cost/coverage probes may be abandoned by a whole-query fallback.
                # Only actual execution sources may date or validate the snapshot pointer.
                with read_scope():
                    plan, _selected = execution_plan(
                        self, compiled, fields, light, strategy, max_parts, groups=groups)
                snapshot = self._build_jql_snapshot(compiled, fields, light, generation, projection, context, plan)
                sid = f"{generation}.{identity}.{uuid4().hex}"
                snapshot_key = f"jqlsnap:v{self.JQL_CACHE_VERSION}:{self.env}:{sid}"
                if not self.cache.set_if_fence(snapshot_key, snapshot, self.JQL_SNAPSHOT_TTL, fence,
                    upstream_validated=bool(snapshot["sourceMetadata"].get("upstreamValidated"))):
                    raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
                return {"snapshotId": sid, "expiresAt": snapshot["createdAt"] + self.JQL_SNAPSHOT_TTL}

            ttl = min(self.s.cache_ttl_seconds, self.JQL_SNAPSHOT_TTL)
            current = self.cache.get(key)
            if current is not None and time.time() > current.get("expiresAt", float("inf")):
                current = self.cache.refresh(key, ttl, build, min_fetched_at=time.time())
            elif current is None:
                current = self.cache.get_or_set_strict(key, ttl, build)[0]
        return read_snapshot(current["snapshotId"])

    @budgeted_query
    def search_issues_page(self, jql, start_at=0, max_results=100, fields=None, light=True,
                           snapshot_id=None, *, strategy="auto", max_parts=64):
        """One deterministic page from the app-composed OR snapshot.

        Unsupported grammar/order keeps Jira pagination. Proven reusable memberships are batched;
        arbitrary cold OR queries use a single cached query. Results are sorted before slicing.
        """
        start = max(0, int(start_at or 0))
        size = max(1, min(int(max_results or 100), 100))
        requested_fields = fields
        if isinstance(requested_fields, (list, tuple, set)):
            requested_fields = ",".join(str(x) for x in requested_fields if str(x).strip())
        requested_fields = (requested_fields or self._issue_fields(light=light)).strip()
        if is_body_projection(requested_fields):
            return search_body_page(self, jql, start_at=start, max_results=size,
                fields=requested_fields, light=light, snapshot_id=snapshot_id,
                strategy=strategy, max_parts=max_parts)
        try:
            with read_scope() as sources:
                compiled = self._compile_jql(jql, strategy=strategy)
                execution_fields = fields_with_order(requested_fields, compiled.order)
                sid, snapshot = self._jql_snapshot(
                    compiled, execution_fields, light, snapshot_id=snapshot_id,
                    strategy=strategy, max_parts=max_parts)
        except JqlUnsupported:
            if snapshot_id:
                raise ValueError("검색 snapshot이 현재 JQL과 일치하지 않습니다. 첫 페이지부터 다시 조회하세요.")
            page = self._legacy_search_issues_page(
                jql, start_at=start, max_results=size, fields=requested_fields, light=light)
            return {**page, "execution": {"requestedStrategy": strategy, "effectiveStrategy": "off",
                "logicalLeafCount": None, "physicalGroupCount": 1,
                "fallbackReason": "unsupported_jql", **current_budget().diagnostics()}}
        for source in sources:
            note_read(source)
        issues = list(snapshot.get("issues") or [])
        page_issues = issues[start:start + size]
        total = len(issues)
        next_start = start + len(page_issues)
        return {
            "startAt": start,
            "maxResults": size,
            "total": total,
            "issues": page_issues,
            "returned": len(page_issues),
            "hasMore": next_start < total,
            "nextStartAt": next_start if next_start < total else None,
            "snapshotId": sid,
            "canonicalJql": compiled.canonical,
            "snapshotCreatedAt": snapshot["createdAt"],
            "snapshotSourceFetchedAt": snapshot["sourceFetchedAt"],
            "snapshotFrozen": bool(snapshot_id),
            "execution": {**snapshot.get("execution", {}), **current_budget().diagnostics()},
        }

    @budgeted_query
    def search_issues_preview(self, jql, *, limit=100, fields=None, light=True):
        """Bounded discovery, independent of exhaustive pages and frozen snapshots."""
        return search_preview(self, jql, limit=limit, fields=fields, light=light)

    def _query_page(self, jql, fields, *, start_at=0, max_results=100, **extra_params):
        provider = self.provider
        if is_body_projection(fields):
            max_results = min(max_results, BODY_PAGE_SIZE)
        params = {"jql": jql, "fields": fields, "maxResults": max_results, **extra_params}
        if start_at is not None:
            params["startAt"] = start_at
        with self._query_scheduler.page_scope(
                parallel_capable=getattr(provider, "supports_parallel", False)):
            resource_pressure.check()
            claim_physical_query(jql)
            return provider.get_json("/rest/api/2/search", params=params)

    def _legacy_search_issues_page(self, jql, start_at=0, max_results=100, fields=None,
                                   light=True, write_through=True):
        """JQL 검색 결과 한 페이지와 Jira pagination metadata를 그대로 돌려준다.

        ``search_issues``는 화면용 편의를 위해 내부에서 모든 페이지를 합쳐 list만 반환한다.
        에이전트 조회는 그 방식으로는 전체 건수와 다음 페이지를 알 수 없고, 임의의 50건
        상한을 두게 된다. 이 메서드는 Jira의 ``startAt``/``maxResults``/``total`` 계약을
        보존한다. 호출자가 페이지를 이어 붙일 때에는 안정적인 ORDER BY와 key 중복 제거를
        책임진다.
        """
        start = max(0, int(start_at or 0))
        size = max(1, min(int(max_results or 100), 100))
        requested_fields = fields
        if isinstance(requested_fields, (list, tuple, set)):
            requested_fields = ",".join(str(x) for x in requested_fields if str(x).strip())
        requested_fields = (requested_fields or self._issue_fields(light=light)).strip()
        fence, started = self.cache.fence(), time.time()
        data = self._query_page(jql, requested_fields, start_at=start, max_results=size)
        if (not isinstance(data, dict) or not isinstance(data.get("issues"), list)
                or data.get("errorMessages") or data.get("errors")):
            if self._looks_anonymous(data):
                raise SessionExpired("익명 응답(검색) — 세션 끊김(재인증 필요).")
            messages = " ".join((data or {}).get("errorMessages") or []) \
                if isinstance(data, dict) else str(data or "")
            raise ValueError(messages or "Jira 검색 응답 형식이 올바르지 않습니다.")
        issues = list(data.get("issues") or [])
        if any(not isinstance(row, dict) or not isinstance(row.get("key"), str) or not row["key"]
               or not isinstance(row.get("fields"), dict) for row in issues):
            raise ValueError("Jira 검색 결과의 issue 형식이 올바르지 않습니다.")
        # 반환된 실제 페이지 크기를 기준으로 다음 위치를 잡는다. Jira는 요청한 maxResults보다
        # 작은 서버 상한을 적용할 수 있으므로 start+요청크기로 넘기면 결과를 건너뛸 수 있다.
        returned = len(issues)
        total = data.get("total")
        next_start = start + returned
        response_start = data.get("startAt", start)
        response_size = data.get("maxResults", size)
        if (type(response_start) is not int or response_start != start
                or type(response_size) is not int or response_size < 0
                or total is not None and (type(total) is not int or total < 0)
                or returned > min(size, response_size)
                or len({row["key"] for row in issues}) != returned
                or total is not None and (returned and next_start > total
                                          or not returned and start < total)):
            raise ValueError("Jira 검색 pagination metadata가 일관되지 않습니다.")
        has_more = bool(returned) and (total is None or next_start < total)
        pfx = "issueL" if light else "issue"
        if write_through and self._projection_covers_issue_cache(requested_fields, light):
            canonical = [(f"{pfx}:{self.env}:{row['key']}", row) for row in issues
                         if row_projection_complete(row, requested_fields)]
            self.cache.set_many_if_fence(canonical, self.s.cache_ttl_seconds, fence,
                fetched_at=started, preserve_newer_keys={key for key, _ in canonical})
        if self.cache.fence() != fence:
            raise QueryStateChanged("티켓이 변경되어 검색 결과를 다시 확인해야 합니다.")
        if write_through:
            # Exhaustive callers own their aggregate observation; a direct page owns only
            # this response, including valid emptiness and projections too narrow to cache.
            policy = current_read_policy()
            fresh_until = started + (policy.max_age_seconds if policy.explicit
                                     else self.s.cache_ttl_seconds)
            compliant = (policy.mode == CacheMode.LIVE or not policy.explicit
                         or time.time() <= fresh_until)
            note_read({"kind": "search", "fetchedAt": started, "freshUntil": fresh_until,
                "displayUntil": started + self.cache.display_ttl("search:page"),
                "state": "fresh" if compliant else "stale", "invalidated": False,
                "upstreamValidated": True, "compliant": compliant})
        return {
            "startAt": start,
            "maxResults": response_size,
            "total": total,
            "issues": issues,
            "returned": returned,
            "hasMore": has_more,
            "nextStartAt": next_start if has_more else None,
        }

    def issue_read_error_kind(self, exc):
        """Classify one issue read without confusing visibility with a dead session.

        Jira commonly hides an issue with either 403 or 404.  Both are terminal for a
        best-effort list row, whereas authentication and transport failures must remain
        retryable and must never be converted into a successful empty relationship.
        """
        status = getattr(exc, "status", None)
        if self._is_permission_failure(exc):
            return "permission"
        if status == 404 or isinstance(exc, (KeyError, LookupError)):
            return "unavailable"
        if isinstance(exc, SessionExpired):
            return "auth"
        if isinstance(exc, (UpstreamUnavailable, TimeoutError, ConnectionError)):
            return "transport"
        return "other"

    def issues_by_keys_result(self, keys, light=False, *, raise_retryable=False):
        """Return rows plus an explicit per-key missing contract.

        Successful rows are warmed in the normal ``issue``/``issueL`` cache.  A failed row is
        never cached.  Callers assembling a progressive UI can therefore keep the successes,
        retry only the missing identities, and silently settle visibility failures without
        pretending auth/network loss was an authoritative empty result.

        ``raise_retryable`` preserves the legacy list API's fail-fast contract for session and
        transport loss while allowing this structured API to return usable partial data.
        """
        requested = [str(key).strip().upper() for key in dict.fromkeys(keys or ()) if key]
        result = {
            "contract": "jira-issues-by-keys.v1",
            "requestedKeys": requested,
            "issues": [],
            "missing": [],
            "complete": True,
        }
        if not requested:
            return result

        cached = self._cached_issues(requested, light=light)
        unresolved = [key for key in requested if cached.get(key) is None]
        capacity_error = None
        if unresolved:
            # Prefetch remains optional. Recheck all hits afterwards: a miss fetch can outlive
            # their TTL or overlap invalidation/replacement of an earlier captured row.
            try:
                resource_pressure.check()
                self.prefetch_issues(unresolved, light=light)
            except Exception as exc:
                if raise_retryable and self.issue_read_error_kind(exc) in ("auth", "transport"):
                    raise
                if isinstance(exc, UpstreamBusy):
                    capacity_error = exc
            cached = self._cached_issues(requested, light=light)

        for key in requested:
            if key not in cached and capacity_error is not None:
                # A refused batch is not permission to fan out into N scalar
                # requests. Reuse completed rows and leave the rest retryable.
                result["missing"].append({"key": key, "kind": "transport",
                    "error": str(capacity_error)[:300], "retryable": True})
                continue
            try:
                # Only unresolved rows use the getter's refresh/stale fallback. Never copy its
                # result back: deliberate stale-offline data must retain its original age.
                if key in cached:
                    raw = cached[key]
                else:
                    resource_pressure.check()
                    raw = self.get_issue_light(key) if light else self.get_issue(key)
            except Exception as exc:
                kind = self.issue_read_error_kind(exc)
                if raise_retryable and kind in ("auth", "transport"):
                    raise
                if isinstance(exc, UpstreamBusy):
                    capacity_error = exc
                result["missing"].append({
                    "key": key, "kind": kind, "error": str(exc)[:300],
                    **({"retryable": True} if isinstance(exc, UpstreamBusy) else {}),
                })
                continue
            if isinstance(raw, dict) and str(raw.get("key") or "").upper() == key:
                result["issues"].append(raw)
                continue
            result["missing"].append({
                "key": key, "kind": "other",
                "error": "Jira issue response did not contain the requested key",
            })
            # A login/error-shaped HTTP-200 payload may have passed through a provider and the
            # generic getter. It is not an issue cache hit; leave both projections retryable.
            self.cache.invalidate_keys([
                f"issue:{self.env}:{key}", f"issueL:{self.env}:{key}",
            ])

        result["complete"] = not result["missing"]
        return result

    def issues_by_keys(self, keys, light=False):
        """키 목록 → 원본 이슈들. 인증/transport 손실은 빈 목록으로 삼키지 않는다.

        ``light=True`` is for list/card projections. It reuses JQL write-through ``issueL`` rows
        instead of fetching full descriptions, attachments and links again.  Visibility and
        isolated malformed-row failures remain best-effort for legacy callers; progressive callers
        use :meth:`issues_by_keys_result` to retain their exact missing-key contract.
        """
        result = self.issues_by_keys_result(keys, light=light, raise_retryable=True)
        if result["missing"]:
            # 못 받은 티켓은 목록에서 그냥 빠진다 — 그 사실을 세어 두지 않으면
            # 화면은 '원래 그만큼뿐' 이라고 말하게 된다(WBS 트리가 그렇게 비었다).
            self.miss_add(len(result["missing"]))
        return result["issues"]

    def s_today(self):
        """오늘 — mock/local 은 world 기준일이 '오늘'이라 실제 날짜와 다르다.
        마감 D-day 계산이 어긋나지 않게 서버가 기준일을 정해 준다."""
        from datetime import date
        if self.env == "prod":
            return date.today()
        try:
            from app.mock.world import get_world
            return get_world().today
        except Exception:
            return date.today()

    def prefetch_issues(self, keys, light=False):
        """Warm full or light ticket caches through bounded Jira search pages.

        prod(SSO)는 모든 호출이 단일 큐로 직렬화되므로 낱개 GET N 번 = N × 왕복이다.
        미리 채워두면 이후 get_issue() 들이 전부 캐시 히트라 왕복이 0 이 된다.
        실패해도 조용히 넘어간다 — 뒤따르는 get_issue 가 개별 조회로 정상 동작한다.
        """
        env = self.env
        # light=True 면 경량 필드로 받아 issueL 에 채운다(뱃지·경량 노드용). 이미 전체(issue:)나
        # 경량(issueL:) 캐시가 있으면 그 티켓은 커버된 것 — 다시 안 받는다(포함관계).
        keys = list(dict.fromkeys(k for k in keys if k))
        cached = self._cached_issues(keys, light=light)
        miss = [key for key in keys if cached.get(key) is None]
        if len(miss) < 2:                 # 1건이면 배치 이득 없음(그냥 개별 조회에 맡긴다)
            return
        fields = self._issue_fields(light=light)
        pfx = "issueL" if light else "issue"
        for i in range(0, len(miss), self.ISSUE_BATCH):
            chunk = miss[i:i + self.ISSUE_BATCH]
            fence = self.cache.fence()
            start, snapshot_id, seen = 0, None, set()
            query = "key in (%s) ORDER BY key ASC" % ",".join(chunk)
            while True:
                collected = time.time()
                try:
                    resource_pressure.check()
                    with read_scope() as sources:
                        data = self.search_issues_page(query, start_at=start,
                            max_results=len(chunk), fields=fields, light=light, snapshot_id=snapshot_id)
                except (SessionExpired, UpstreamUnavailable, TimeoutError, ConnectionError):
                    raise
                except Exception:
                    return
                for source in sources:
                    note_read(source)
                rows = data.get("issues") or []
                keys = [row.get("key") for row in rows]
                if (any(key not in chunk or key in seen for key in keys)
                        or len(set(keys)) != len(keys)):
                    return
                seen.update(keys)
                validated = bool(sources) and all(source.get("upstreamValidated", False) for source in sources)
                fetched = [source["fetchedAt"] for source in sources]
                if data.get("snapshotSourceFetchedAt") is not None:
                    fetched.append(data["snapshotSourceFetchedAt"])
                canonical = [(f"{pfx}:{env}:{row['key']}", row) for row in rows
                             if row_projection_complete(row, fields)]
                # Cached physical pages retain their original source age and
                # validation status. Publish only this page, without retaining
                # every description in an aggregate prefetch graph.
                if not self.cache.set_many_if_fence(canonical, self.s.cache_ttl_seconds, fence,
                    fetched_at=min(fetched, default=collected), upstream_validated=validated,
                    preserve_newer_keys={key for key, _ in canonical},
                    revalidate_equal_preserved=validated):
                    return
                if not data.get("hasMore"):
                    break
                next_start = data.get("nextStartAt")
                if type(next_start) is not int or not start < next_start < len(chunk):
                    return
                start, snapshot_id = next_start, data.get("snapshotId")
                del rows, data, canonical

    @budgeted_query
    def _search(self, jql, cache_key=None, max_results=200, light=True, ttl=None, *, strategy="auto", max_parts=64):
        fields = self._issue_fields(light=light)
        fence = self.cache.fence()
        try:
            compiled = self._compile_jql(jql, strategy=strategy)
            execution_fields = fields_with_order(fields, compiled.order)
            _sid, snapshot = self._jql_snapshot(compiled, execution_fields, light,
                                               strategy=strategy, max_parts=max_parts)
            issues = list(snapshot.get("issues") or [])
            if max_results is not None:
                issues = issues[:max(0, int(max_results))]
            if cache_key:
                # Preserve observability/compatibility for existing mt:/epic_* cache namespaces;
                # normalized leaf and snapshot keys remain the source used for cache hits.
                self.cache.set_if_fence(cache_key + (":light" if light else ""), issues,
                    ttl or self.s.cache_ttl_seconds, fence, fetched_at=snapshot["sourceFetchedAt"],
                    upstream_validated=snapshot["sourceUpstreamValidated"])
            return issues
        except JqlUnsupported:
            return self._legacy_search(
                jql, cache_key=cache_key, max_results=max_results, light=light, ttl=ttl)

    def _legacy_search(self, jql, cache_key=None, max_results=200, light=True, ttl=None):
        """JQL 검색 → 원본 이슈 리스트. 결과를 티켓 단위 캐시에 write-through.
        (검색 자체도 cache_key 주면 캐시 — 같은 목록 재조회 절약).

        **기본이 light** 다 — 목록/롤업/워크로드/VIT 어디도 무거운 필드를 안 읽으므로 항상 경량으로
        받는다(가장 큰 절감은 description). full 이 정말 필요한 자리는 없다(있으면 명시적으로 끈다).
        light=True 면 **무거운 필드(description·issuelinks·attachment)를 빼고** 받는다. 캐시는 **포함관계**로 재사용한다:
          · light 요청은 full 캐시(상위집합)가 있으면 그걸 쓴다(cache_key). 없으면 light 캐시.
          · full 요청은 full 캐시만 쓴다(light 는 필드가 모자라 full 을 만족 못 시킴).
        write-through 도 분리한다: full 은 issue:{key}(전체), light 는 issueL:{key}(경량) 로 —
        경량 이슈가 전체 이슈 캐시를 오염시켜 관련/첨부(issuelinks·attachment 사용)를 깨지 않게."""
        fields = self._issue_fields(light=light)
        fence, collected = self.cache.fence(), time.time()
        upstream_validated = True

        def do():
            issues, start = [], 0
            while True:
                data = self._query_page(jql, fields, start_at=start)
                # 검색 응답이 아니면(예: 인증 끊긴 Jira 의 로그인 HTML) 그 자리에서 멈춘다.
                # ★ 예전엔 여기서 곧장 SessionExpired 를 올렸는데, 검색은 VIT·WBS·워크로드·
                #   내 Task 에서 쉴 새 없이 돈다 — 응답이 조금만 예상과 달라도 그때마다 세션을
                #   '죽음' 으로 표시하고 로그인 창이 떴다(어제부터 '인증 계속 풀림' 의 정체).
                #   대신 **빈 목록은 캐시하지 않는** 것으로 0건 오염을 막고(아래), 여기서는
                #   그 페이지만 버리고 지금까지 모은 것을 돌려준다. 세션이 진짜 죽었으면
                #   provider 가 401 에서 이미 SessionExpired 를 던졌을 것이다.
                if not isinstance(data, dict) or "issues" not in data:
                    if self._looks_anonymous(data):
                        raise SessionExpired("익명 응답(검색) — 세션 끊김(재인증 필요).")
                    # 없는 커스텀 필드 때문이면 그 필드 빼고 이 페이지만 다시(로그는 _note 가 1회).
                    if self._note_bad_field(data):
                        data = self._query_page(jql, self._issue_fields(light=light), start_at=start)
                        if isinstance(data, dict) and "issues" in data:
                            batch = data.get("issues", [])
                            issues.extend(batch); start += len(batch)
                            if (start >= data.get("total", 0) or not batch
                                    or (max_results is not None and start >= max_results)):
                                break
                            continue
                    # 자식 없는 Epic 은 Jira DC 가 400 에러로 답한다 — 첫 페이지의 정상적인
                    # '0건' 만 허용한다. 중간 페이지의 비정상 응답을 부분 성공으로 돌려주면
                    # 이미 받은 앞 페이지만 목록 캐시에 굳어 실제 티켓이 사라진다.
                    msgs = " ".join((data or {}).get("errorMessages") or []) if isinstance(data, dict) else ""
                    if "parent epic" in msgs.lower() and start == 0 and not issues:
                        return []
                    self._log_once("search-odd",
                                   f"[search] 검색 응답 아님: {str(data)[:120]}")
                    raise ValueError(msgs or "Jira 검색 응답 형식이 올바르지 않습니다.")
                batch = data.get("issues", [])
                issues.extend(batch)
                start += len(batch)
                if (start >= data.get("total", 0) or not batch
                        or (max_results is not None and start >= max_results)):
                    break
            return issues
        if cache_key:
            # ★ **빈 목록은 캐시하지 않는다.** 인증이 끊긴 순간에 한 번 0건이 잡히면 그 0건이
            #   TTL 동안(그리고 SWR 로 그 뒤로도) 사실처럼 서빙된다 — PMO_VIT 가 계속 '현안 없음'
            #   이었던 이유다. 목록 조회는 다시 받으면 그만이라 빈 값을 굳힐 이유가 없다.
            #   (진짜로 0건인 프로젝트에서는 매번 한 번 더 묻는 것뿐이다.)
            # 포함관계 재사용: light 요청도 full 캐시(cache_key)가 있으면 그걸 쓴다(상위집합).
            source_keys = [cache_key, cache_key + ":light"] if light else [cache_key]
            cached = self.cache.get_many_with_metadata(source_keys)
            entry = cached.get(cache_key)
            hit = entry[0] if entry is not None else None
            if hit is None and light:
                entry = cached.get(cache_key + ":light")
                hit = entry[0] if entry is not None else None
            if hit is not None:
                issues = hit
                collected = entry[1]["fetchedAt"]
                upstream_validated = bool(entry[1].get("upstreamValidated"))
            else:
                issues = do()
                if issues:
                    self.cache.set_if_fence(cache_key + (":light" if light else ""),
                                           issues, ttl or self.s.cache_ttl_seconds, fence,
                                           fetched_at=collected)
        else:
            issues = do()
        # write-through: full 은 issue:{key}(전체), light 는 issueL:{key}(경량) 로 분리한다.
        # 경량 이슈로 전체 이슈 캐시를 덮으면 관련(issuelinks)·첨부(attachment)가 빈 채로 보인다.
        pfx = "issueL" if light else "issue"
        for it in issues:                       # write-through: 각 티켓 개별 캐시
            if it.get("key"):
                self.cache.set_if_fence(f"{pfx}:{self.env}:{it['key']}", it,
                    self.s.cache_ttl_seconds, fence, fetched_at=collected,
                    upstream_validated=upstream_validated)
        return issues

    # ── Epic 자식 조회 ──
    def epic_issues(self, epic_key):
        real = self._resolve(epic_key)
        cache_key = f"epic_issues:{self.env}:{real}"
        try:
            data, _hit = self.cache.get_or_set(
                cache_key, self.s.cache_ttl_seconds,
                lambda: self._complete_result(lambda: self._fetch_epic_children(real)))
        except _UncacheablePartial as exc:
            return exc.value
        return data

    def _fetch_epic_children(self, epic_key):
        """Epic 자식 조회 → 정규화. 검색 결과는 티켓 단위 캐시로 write-through."""
        sp = self.s.sp_field_id
        keys = self.direct_child_keys(epic_key, parent_type="Epic")
        raw = self.issues_by_keys(keys, light=True)
        return [_normalize_issue(it, sp) for it in raw]

    def epic_tree(self, epic_key):
        """Epic 자식(Story/Task/Bug) + 각 자식의 Sub-Task — WBS Gantt 다계층 트리(표시용).
        같은 티켓 단위 캐시(epic_children/issue)를 재사용하므로 추가 상위호출 거의 없음."""
        real = self._resolve(epic_key)
        try:
            return self.cache.get_or_set(
                f"epic_tree:{self.env}:{real}", self.s.cache_ttl_seconds,
                lambda: self._complete_result(lambda: self._build_epic_tree(real)))[0]
        except _UncacheablePartial as exc:
            return exc.value

    def _build_epic_tree(self, epic_key):
        sp = self.s.sp_field_id
        task_keys = self.direct_child_keys(epic_key, parent_type="Epic")
        raws = self.issues_by_keys(task_keys, light=True)
        child_keys = self._direct_child_keys_reader(raw.get("key") for raw in raws)
        sub_keys_by_parent = {
            raw.get("key"): child_keys(raw.get("key"), parent_issue=raw)
            for raw in raws if raw.get("key")
        }
        all_sub_keys = list(dict.fromkeys(
            sub_key for keys in sub_keys_by_parent.values() for sub_key in keys))
        sub_by_key = {
            raw.get("key"): raw for raw in self.issues_by_keys(all_sub_keys, light=True)
            if raw.get("key")
        }
        out = []
        for raw in raws:
            node = _display_node(raw, sp)
            node["children"] = [
                _display_node(sub_by_key[sub_key], sp)
                for sub_key in sub_keys_by_parent.get(raw.get("key"), ())
                if sub_key in sub_by_key
            ]
            out.append(node)
        return out

    def epic_name(self, epic_key):
        """Epic label backed by the shared 12-hour metadata cache.

        The key remains a presentation fallback only.  It is deliberately never written back as
        a successful name, so a temporary Jira/auth failure remains retryable.
        """
        key = str(self._resolve(epic_key) or "").strip().upper()
        if not key:
            return epic_key
        try:
            meta = self.epic_metadata(key)
            return (meta or {}).get("title") or epic_key
        except Exception:
            return epic_key

    def _pmap(self, items, fn):
        """items 를 fn 으로 매핑 — provider 가 병렬 안전(basic/PAT)이면 스레드풀, 아니면 순차.
        (SSO/mock 은 순차. cache.get_or_set 은 producer 중 lock 을 안 잡아 네트워크 병렬 유효.)"""
        items = list(items)
        prov = self.provider
        if prov is not None and getattr(prov, "supports_parallel", False) and len(items) > 1:
            def observed(indexed):
                index, item = indexed
                self.miss_begin()
                try:
                    return index, fn(item), self.miss_count()
                finally:
                    self.miss_begin()
            results = sorted(self._query_scheduler.run_bounded(enumerate(items), observed))
            self.miss_add(sum(missing for _index, _value, missing in results))
            return [value for _index, value, _missing in results]
        return [fn(x) for x in items]

    def epic_progress_map(self, plan):
        """plan 의 모든 Epic 에 대해 진척률 dict 반환 {key -> {...,name}}. Epic 단위 병렬 조회."""
        keys, seen = [], set()
        for w in plan["wbs"]:
            for e in w["epics"]:
                if e["key"] not in seen:
                    seen.add(e["key"]); keys.append(e["key"])
        self.prefetch_issues([self._resolve(k) for k in keys], light=True)
        self._prime_epic_memberships(keys)
        results = self._pmap(keys, self.epic_progress_one)
        return {k: r for k, r in zip(keys, results)}

    # ── 기능2: PMO_VIT 현안 ──
    # 진척 = Root 현안의 자손 티켓 "개수 기반"(done/total). 시작·마감·소식·코멘트 포함.
    # (local/prod 경로는 라이브 Jira 대상 Phase B 에서 검증/심화 — 자손 깊이 등)
    def vit_issues(self, plan, people, epic_prog=None):
        # 조립 결과를 **SWR** 캐시 → 만료돼도 옛 forest 를 즉시 주고 재조립은 백그라운드로
        # (부품 vit_bases/vit_tree 는 이미 SWR — 이제 조립 결과도 동기 재빌드 대기가 없다).
        return self._swr(f"vit_build:{self.env}", self._fetch_vit)

    def vit_bases(self):
        """PMO_VIT 루트의 **경량 base 목록**(트리 없음) — 모듈 분류·중복제거용.
        모듈별 병렬 조회의 진입점: 이것만 있으면 각 모듈이 자기 루트만 조립할 수 있다."""
        def do():
            roots = self._search(
                f'project={self.s.project_key} AND labels="PMO_VIT" ORDER BY updated DESC',
                cache_key=f"vit_list:v2:{self.env}")
            return [self._vit_base(it) for it in roots]
        # 키에 v2 를 붙여 **예전에 박힌 빈 목록을 통째로 버린다**. 규칙을 고쳐도 이미 캐시에
        # 들어간 0건은 그대로 남아, 고친 코드가 도는데도 화면은 계속 비어 있었다.
        return self._swr(f"vit_bases:v2:{self.env}", do)

    def vit_tree_of(self, key, itype):
        """루트 하나의 자손 트리 — 루트 단위 캐시(모듈별 조회끼리 공유·재사용)."""
        return self._swr(f"vit_tree:{self.env}:{key}", lambda: self._vit_tree(key, itype))

    def vit_with_trees(self, bases):
        """주어진 base 들에 트리를 붙인다(루트 단위 병렬). 모듈별 엔드포인트가 사용."""
        def build(b):
            return dict(b, tree=self.vit_tree_of(b["key"], b["type"]))
        return self._pmap(bases, build)

    def _fetch_vit(self):
        # 전체(비분할) 경로 — 모듈별 경로와 동일한 캐시(vit_bases/vit_tree)를 재사용한다.
        return self.vit_with_trees(self.vit_bases())

    def _vit_base(self, issue):
        f = issue.get("fields", {}) or {}
        comps = f.get("components") or []
        status = f.get("status") or {}
        assignee = f.get("assignee") or {}
        cat = _norm_cat((status.get("statusCategory") or {}).get("key"))
        created = (f.get("created") or "")[:10] or None
        updated = f.get("updated") or None          # 전체 datetime 유지 → Updated At 시간표시
        ancestors = []
        if f.get("parent"):
            ancestors.append(f["parent"].get("key"))
        if f.get(self.s.epic_link_field_id):
            ancestors.append(f[self.s.epic_link_field_id])
        return {
            "key": issue.get("key", ""), "summary": f.get("summary", ""),
            "type": (f.get("issuetype") or {}).get("name", ""),
            "module": comps[0]["name"] if comps else "Module 미지정",
            "assignee": assignee.get("displayName") or assignee.get("name"),
            "start": created, "created": created,
            "started": _started_from(created, updated, cat), "updated": updated,
            "due": f.get("duedate"),
            "statusCategory": cat, "status": status.get("name", ""),
            "ancestors": [a for a in ancestors if a],
        }

    def _node_from_issue(self, issue):
        f = issue.get("fields", {}) or {}
        node = {
            "key": issue.get("key", ""),
            "summary": f.get("summary", ""),
            "type": (f.get("issuetype") or {}).get("name", ""),
            "assignee": real_name((f.get("assignee") or {}).get("displayName")
                                  or (f.get("assignee") or {}).get("name")),
            "statusCategory": _norm_cat(((f.get("status") or {}).get("statusCategory") or {}).get("key")),
            "status": ((f.get("status") or {}).get("name") or ""),
            "created": f.get("created") or None,          # 전체 datetime 유지(뉴스 시간표시)
            "updated": f.get("updated") or None,
            "resolved": f.get("resolutiondate") or None,
            "children": [],
        }
        # 하위(Sub-task)도 개별 티켓으로 조회 → 티켓 단위 캐시. 노드는 경량 필드만 쓰므로 경량 조회.
        # (개별 실패는 여기서 miss 로 세므로 경량 조회여도 부분실패 집계는 그대로 동작한다.)
        child_keys = self.direct_child_keys(node["key"], parent_issue=issue,
                                            parent_type=node["type"])
        self.prefetch_issues(child_keys, light=True)
        for skey in child_keys:
            try:
                node["children"].append(self._node_from_issue(self.get_issue_light(skey)))
            except Exception:
                # 삼키되 **세어 둔다** — 안 그러면 못 받은 하위가 '없는 하위' 가 된다.
                self.miss_add()
        return node

    def _vit_tree(self, key, itype):
        """Root 자손 트리 — 모든 노드를 get_issue_light/_search(티켓 단위 캐시)로 조회.
        노드는 경량 필드(_node_from_issue)만 쓰므로 전 구간 경량으로 받는다(Epic 자식 검색·서브태스크 모두)."""
        try:
            child_keys = self.direct_child_keys(key, parent_type=itype)
            self.prefetch_issues(child_keys, light=True)   # 자식 원본을 한 번에(경량)
            return [self._node_from_issue(self.get_issue_light(child_key))
                    for child_key in child_keys]
        except Exception:
            # 트리를 통째로 못 만들었다 — 빈 트리로 내려가되 '못 만들었다' 는 남긴다.
            self.miss_add()
            return []

    # 캐시에 담아 두는 코멘트 수. 캐시 키(`comments:{env}:{key}`)에 limit 이 없으므로
    # **적게 요청한 호출이 먼저 오면 많이 요청한 호출까지 그 수에 묶인다** — 실제로
    # get_ticket(5건)이 먼저 돌면 RAG 색인·본문 검색이 조용히 5건만 받았다. 그래서
    # 조회는 항상 이 수로 하고, 자르는 것은 **읽는 쪽**이 한다(왕복 수는 그대로).
    CACHE_COMMENTS = 20
    # Read-only evidence acquisition has a different contract from the UI cache above.  It
    # may prove complete coverage, but it must never turn an unbounded comment history into
    # an LLM payload.  Callers receive an explicit incomplete ledger once this cap is hit.
    COMMENT_SNAPSHOT_CAP = 200
    COMMENT_SNAPSHOT_PAGE_SIZE = 50
    DIRECT_CHILD_SNAPSHOT_CAP = 100
    UI_COMMENT_CAP = 100
    UI_COMMENT_MAX_BYTES = 1024 * 1024
    UI_COMMENT_MAX_ROW_BYTES = 128 * 1024
    UI_COMMENT_SECONDS = 10
    UI_COMMENT_COLLECTION_SECONDS = 240
    UI_DESCRIPTION_MAX_BYTES = 512 * 1024
    UI_ISSUE_SOURCE_MAX_BYTES = 8 * 1024 * 1024

    def _oversized_comment(self, comment):
        c = comment if isinstance(comment, dict) else {}
        return {"id": str(c.get("id") or ""), "date": c.get("created") or "",
                "updated": c.get("updated") or "", "html": "", "bodyTooLarge": True,
                "author": real_name((c.get("author") or {}).get("displayName")
                                    or (c.get("author") or {}).get("name")),
                "authorId": (c.get("author") or {}).get("name")}

    def _comment_source_links(self, rows, key):
        from urllib.parse import quote
        return [dict(row, originalUrl=self.s.jira_base.rstrip("/") + "/browse/" + quote(key, safe="")
                     + "?focusedCommentId=" + quote(row["id"], safe="") + "#comment-" + quote(row["id"], safe=""))
                if row.get("bodyTooLarge") else row for row in rows]

    def _project_comment_row(self, comment, *, proxy_media=True, allow_large=False):
        """Normalize one provider comment for both cached UI and evidence snapshots."""
        c = comment if isinstance(comment, dict) else {}
        # Check source before any HTML/wiki parsing, media rewriting or string copies.
        # Evidence snapshots retain their separate raw, bounded pagination contract.
        if proxy_media and not allow_large and encoded_size(c) > self.UI_COMMENT_MAX_ROW_BYTES:
            return self._oversized_comment(c)
        rb = c.get("renderedBody")
        body = c.get("body") or ""
        if rb and str(rb).strip():
            html = sanitize_html(_revive_checkboxes(rb))
        elif _looks_like_html(body):
            html = sanitize_html(_revive_checkboxes(body))
        elif self._comment_fmt() == "wiki":
            from app.content.wikihtml import wiki_to_html
            html = sanitize_html(_revive_checkboxes(flatten_mentions_html(
                wiki_to_html(body, self.display_name_cached))))
        else:
            html = text_to_html(body)
        html = tidy_html(html)
        html = _sync_checkboxes(html, c.get("body"))
        html = mark_explicit_jira_links(html, c.get("body"))
        html = shorten_mention_names(html)
        # Evidence snapshots are consumed as plain text and deliberately avoid environment-
        # dependent media rewriting.  The cached UI path keeps its historical behavior.
        if proxy_media:
            html = _lazy_read_images(self._proxy_media(html))
        row = {
            "id": str(c.get("id") or ""),
            "date": c.get("created") or "",
            "updated": c.get("updated") or "",
            "author": real_name((c.get("author") or {}).get("displayName")
                                or (c.get("author") or {}).get("name")),
            "authorId": (c.get("author") or {}).get("name"),
            "html": html,
        }
        return self._oversized_comment(c) if proxy_media and not allow_large and encoded_size(row) > self.UI_COMMENT_MAX_ROW_BYTES else row

    def issue_comment(self, key, comment_id):
        """Complete rich body for an individually displayed comment, irrespective of list budgets."""
        from app.jira.comment_detail import read_raw_comment
        started, fence = time.time(), self.cache.fence()
        raw = read_raw_comment(self, key, comment_id)
        if raw is None:
            return None
        row = self._project_comment_row(raw, allow_large=True)
        unchanged = fence == self.cache.fence()
        policy = current_read_policy()
        note_read({'kind': 'comments', 'fetchedAt': started,
                   'freshUntil': started + self.s.cache_ttl_seconds,
                   'displayUntil': started + self.cache.display_ttl(f'comments:{self.env}:{key}'),
                   'state': 'fresh', 'invalidated': not unchanged, 'upstreamValidated': unchanged,
                   'compliant': unchanged and (policy.mode == CacheMode.LIVE or not policy.explicit
                       or time.time() - started <= policy.max_age_seconds)})
        return {**row, 'complete': unchanged, 'partial': not unchanged,
                'fetchedAt': started if unchanged else None}

    def _issue_comments(self, key, limit=5, *, fresh_after=None):
        """코멘트 — `comments:{env}:{key}` 로 티켓 단위 캐시(항상 CACHE_COMMENTS 건 보관)."""
        want = max(1, int(limit or 5))
        from app.jira.comment_snapshot import cached_complete_comments, ordered_comments
        shared = cached_complete_comments(self, key, fresh_after=fresh_after, for_ui=True)
        if shared is not None:
            raw_rows, _sources = shared
            rows, _reason = self._bounded_ui_comment_rows(ordered_comments(
                raw_rows, newest_first=True)[:min(want, self.CACHE_COMMENTS)])
            if _reason in ("resource_pressure", "time_budget"):
                raise UpstreamBusy("댓글 처리 여유가 부족합니다. 잠시 후 다시 시도해 주세요.")
            return self._comment_source_links(rows, key)

        def do():
            fence = self.cache.fence()
            started = time.time()
            data = self.provider.get_json(
                f"/rest/api/2/issue/{key}/comment",
                params={"maxResults": self.CACHE_COMMENTS, "orderBy": "-created",
                        "expand": "renderedBody"})
            if current_read_policy().explicit:
                from app.infra.cache import CacheReadPolicyError
                if self._looks_anonymous(data):
                    raise SessionExpired("Jira 댓글 응답이 익명 세션을 나타냅니다.")
                if not isinstance(data, dict) or not isinstance(data.get("comments"), list):
                    raise CacheReadPolicyError("Requested comment preview could not be verified")
            rows, _reason = self._bounded_ui_comment_rows((data.get("comments") or [])[:self.CACHE_COMMENTS])
            if _reason in ("resource_pressure", "time_budget"):
                raise UpstreamBusy("댓글 처리 여유가 부족합니다. 잠시 후 다시 시도해 주세요.")
            total = data.get("total")
            ids = [row.get("id") for row in rows]
            if current_read_policy().explicit:
                preview_complete = (type(total) is int and total >= 0 and data.get("startAt") == 0
                                    and len(rows) == min(total, self.CACHE_COMMENTS)
                                    and all(ids) and len(set(ids)) == len(ids)
                                    and not any(row.get("bodyTooLarge") for row in rows)
                                    and not (data.get("error") or data.get("errors")
                                             or data.get("errorMessages") or data.get("partial")))
                if not preview_complete:
                    raise CacheReadPolicyError("Requested comment preview was incomplete")
            complete = (type(total) is int and total >= 0 and data.get("startAt") == 0
                        and total == len(rows) and all(ids) and len(set(ids)) == len(ids)
                        and not any(row.get("bodyTooLarge") for row in rows))
            coverage_key = f"comments:{self.env}:{key}:coverage"
            self.cache.set_if_fence(coverage_key,
                {"total": total if type(total) is int and total >= 0 else None,
                 "complete": complete, "signature": _comment_signature(rows)},
                self.s.cache_ttl_seconds, fence, fetched_at=started)
            note_read(self.cache.metadata(coverage_key))
            return rows
        cache_key = f"comments:{self.env}:{key}"
        source = self.cache.metadata(cache_key) if fresh_after is not None else None
        if fresh_after is not None and (not source or source["invalidated"]
                                       or source["fetchedAt"] * 1000 < fresh_after):
            # A newer detail cannot acknowledge an older cached comment list. Join this
            # key's normal refresh flight and await its result; failures keep the display
            # copy and its source age, but must not be returned as a proven fresh list.
            rows = self.cache.refresh(cache_key, self.s.cache_ttl_seconds, do,
                                      min_fetched_at=fresh_after / 1000)
        else:
            rows = self.cache.get_or_set(cache_key, self.s.cache_ttl_seconds, do)[0]
        rows, _reason = self._bounded_ui_comment_rows(rows[:want], projected=True)
        if _reason in ("resource_pressure", "time_budget"):
            raise UpstreamBusy("댓글 처리 여유가 부족합니다. 잠시 후 다시 시도해 주세요.")
        return self._comment_source_links(rows, key)

    def comment_coverage(self, key, rows):
        from app.jira.comment_snapshot import cached_complete_comments, ordered_comments
        shared = cached_complete_comments(self, key, for_ui=True)
        if shared is not None:
            raw_rows, _sources = shared
            preview = [self._project_comment_row(row) for row in ordered_comments(
                raw_rows, newest_first=True)[:self.CACHE_COMMENTS]]
            if _comment_signature(rows) == _comment_signature(preview):
                return {"complete": len(raw_rows) <= self.CACHE_COMMENTS
                        and not any(row.get("bodyTooLarge") for row in rows), "total": len(raw_rows)}
        hit = self.cache.get_alive(f"comments:{self.env}:{key}:coverage", record=False)
        proof = hit[0] if hit and isinstance(hit[0], dict) else {}
        matches = proof.get("signature") == _comment_signature(rows)
        return {"complete": bool(matches and proof.get("complete")
                                 and not any(row.get("bodyTooLarge") for row in rows)),
                "total": proof.get("total") if matches else None}

    def issue_comments_complete(self, key, *, fresh_after=None):
        """Dialog-only coverage, sharing completed snapshots and the normal mutation prefix."""
        from app.jira.comment_snapshot import cached_complete_comments, ordered_comments
        shared = cached_complete_comments(self, key, fresh_after=fresh_after, for_ui=True)
        if shared is not None:
            raw_rows, sources = shared
            rows, reason = self._bounded_ui_comment_rows(ordered_comments(raw_rows, newest_first=True))
            if reason:
                return self._incomplete_ui_comments(key, rows, len(raw_rows), reason)
            return {"key": key, "comments": self._comments_display_ownership(rows),
                    "total": len(rows), "returned": len(rows), "pages": 1,
                    "complete": True, "hasMore": False, "remaining": 0,
                    "fetchedAt": min(source["fetchedAt"] for source in sources)}
        base_key = f"comments:{self.env}:{key}"
        with read_scope(strict=revalidating()) as base_sources:
            base, source = self.cache._display_snapshot(base_key)
            complete_base = (base and source and not source["invalidated"]
                and (fresh_after is None or source["fetchedAt"] * 1000 >= fresh_after)
                and self.comment_coverage(key, base[0])["complete"])
        if complete_base:
            for observed in base_sources:
                note_read(observed)
            rows, reason = self._bounded_ui_comment_rows(base[0], projected=True)
            if reason:
                return self._incomplete_ui_comments(key, rows, len(base[0]), reason)
            return {"key": key, "comments": self._comments_display_ownership(rows), "total": len(rows), "returned": len(rows),
                    "pages": 1, "complete": True, "hasMore": False, "remaining": 0,
                    "fetchedAt": source["fetchedAt"]}

        cache_key = base_key + ":full"
        def produce():
            started = time.time()
            fence = self.cache.fence()
            with background_upstream():
                snapshot = self.comment_snapshot(key, _for_ui=True)
            if not snapshot["complete"]:
                raise _UncacheablePartial(snapshot)
            # The first page predates later pages. Finish time would wrongly prove coverage
            # of an edit made to an earlier page while the remaining pages were loading.
            unchanged = fence == self.cache.fence()
            policy = current_read_policy()
            compliant = unchanged and (policy.mode == CacheMode.LIVE or not policy.explicit
                                        or time.time() - started <= policy.max_age_seconds)
            note_read({"kind": "comments", "fetchedAt": started,
                       "freshUntil": started + self.s.cache_ttl_seconds,
                       "displayUntil": started + self.cache.display_ttl(cache_key), "state": "fresh",
                       "invalidated": not unchanged, "upstreamValidated": unchanged, "compliant": compliant})
            return snapshot
        try:
            with read_scope(strict=revalidating()) as sources:
                snapshot = self.cache.refresh(cache_key, self.s.cache_ttl_seconds, produce,
                    min_fetched_at=fresh_after / 1000 if fresh_after is not None else None)
        except _UncacheablePartial as exc:
            return {**exc.value, "partial": True, "fetchedAt": None}
        for observed in sources:
            note_read(observed)
        # Older retained snapshots may predate the collector's admission bounds.
        rows, reason = self._bounded_ui_comment_rows(snapshot["comments"], projected=True)
        if reason:
            return self._incomplete_ui_comments(key, rows, snapshot.get("total"), reason)
        # The row may already have been replaced by a newer request. Use the provenance
        # delivered with this flight's result, never that newer row's timestamp.
        source = min((row for row in sources if row.get("kind") == "comments"),
                     key=lambda row: row["fetchedAt"], default=None)
        if (not source or source["invalidated"]
                or (fresh_after is not None and source["fetchedAt"] * 1000 < fresh_after)):
            return {**snapshot, "complete": False, "partial": True, "hasMore": True, "fetchedAt": None,
                    "incompleteReason": "changed_during_read"}
        return {**snapshot, "comments": self._comments_display_ownership(snapshot["comments"]),
                "fetchedAt": source["fetchedAt"]}

    def _incomplete_ui_comments(self, key, rows, total, reason):
        return {"key": key, "comments": self._comments_display_ownership(self._comment_source_links(rows, key)),
                "total": total, "returned": len(rows), "complete": False, "partial": True,
                "hasMore": True, "remaining": max(0, total - len(rows)) if type(total) is int else None,
                "nextStartAt": len(rows), "incompleteReason": reason, "fetchedAt": None}

    def _bounded_ui_comment_rows(self, source, *, projected=False):
        rows, used, started = [], 2, time.monotonic()
        try:
            for raw in source:
                resource_pressure.check()
                if time.monotonic() - started >= self.UI_COMMENT_SECONDS:
                    return rows, "time_budget"
                if len(rows) >= self.UI_COMMENT_CAP:
                    return rows, "cap_exceeded"
                if encoded_size(raw) > self.UI_COMMENT_MAX_ROW_BYTES:
                    rows.append({**{field: raw.get(field) for field in (
                        "id", "date", "updated", "author", "authorId")}, "html": "", "bodyTooLarge": True}
                        if projected else self._oversized_comment(raw))
                    return rows, "comment_too_large"
                row = raw if projected else self._project_comment_row(raw)
                size = encoded_size(row) + 1
                if used + size > self.UI_COMMENT_MAX_BYTES:
                    return rows, "byte_budget"
                rows.append(row)
                used += size
                if row.get("bodyTooLarge"):
                    return rows, "comment_too_large"
        except ResourceBusy:
            return rows, "resource_pressure"
        return rows, ""

    def issue_comments_page(self, key, *, start_at=0, max_results=20):
        """One bounded rich page, newest first. Whole-thread coverage is never inferred from a slice."""
        if type(start_at) is not int or start_at < 0 or type(max_results) is not int or not 1 <= max_results <= 20:
            raise ValueError("Invalid comment page bounds")
        resource_pressure.check()
        fence = self.cache.fence()
        data = self.provider.get_json(f"/rest/api/2/issue/{key}/comment", params={
            "startAt": start_at, "maxResults": max_results, "orderBy": "-created", "expand": "renderedBody"})
        if self._looks_anonymous(data):
            raise SessionExpired("Jira 댓글 응답이 익명 세션을 나타냅니다.")
        total = data.get("total") if isinstance(data, dict) else None
        raw_rows = data.get("comments") if isinstance(data, dict) else None
        valid = (type(total) is int and total >= 0 and type(data.get("startAt")) is int and data.get("startAt") == start_at
                 and isinstance(raw_rows, list) and len(raw_rows) <= max_results
                 and all(isinstance(row, dict) and row.get("id") for row in raw_rows)
                 and len({str(row["id"]) for row in raw_rows}) == len(raw_rows)
                 and (bool(raw_rows) or start_at >= total) and start_at + len(raw_rows) <= max(start_at, total)
                 and not any(data.get(field) for field in ("error", "errors", "errorMessages", "partial")))
        if not valid:
            return {**self._incomplete_ui_comments(key, [], total, "invalid_page"),
                    "startAt": start_at, "sourceReturned": 0, "pageComplete": False, "nextStartAt": None}
        started = time.monotonic()  # Network time has its own provider deadline.
        rows, skipped, used, reason = [], [], 2, ""
        for raw in raw_rows:
            resource_pressure.check()
            if time.monotonic() - started >= self.UI_COMMENT_SECONDS:
                reason = "time_budget"
                break
            row = self._project_comment_row(raw)
            size = encoded_size(row) + 1
            if used + size > self.UI_COMMENT_MAX_BYTES:
                reason = "byte_budget"
                break
            rows.append(row)
            used += size
            if row.get("bodyTooLarge"):
                reason = "comment_too_large"
                skipped.append({"id": row["id"], "index": start_at + len(rows) - 1})
        if fence != self.cache.fence():
            reason = "changed_during_read"
        next_start = start_at + len(rows)
        more = next_start < total
        page_complete = not reason and len(rows) == len(raw_rows)
        return {"key": key, "comments": self._comments_display_ownership(self._comment_source_links(rows, key)), "total": total,
                "startAt": start_at, "returned": len(rows), "sourceReturned": len(rows),
                "pageComplete": page_complete, "complete": page_complete and start_at == 0 and not more,
                "partial": not page_complete, "hasMore": more, "nextStartAt": next_start if more and rows else None,
                "remaining": max(0, total - next_start), "incompleteReason": reason or None,
                "skipped": skipped, "fetchedAt": None}

    def _comments_display_ownership(self, rows):
        # The normal comments request already resolved this identity. Full coverage must not
        # add an auth lookup, nor cache actor-specific flags inside the shared snapshot.
        hit = self.cache.get_alive(f"myself:{self.env}", record=False)
        me = str((hit[0].get("id") if hit and isinstance(hit[0], dict) else "") or "").casefold()
        return [dict(row, mine=str(row.get("authorId") or "").casefold() == me)
                for row in rows] if me else rows

    def comment_snapshot(self, key, *, cap=None, page_size=None, _for_ui=False):
        """Return a bounded, pagination-proven comment snapshot for evidence acquisition.

        This deliberately bypasses the 20-row UI cache.  ``complete`` means the provider
        supplied a stable integer total no larger than the configured cap and every ordered
        page through that total was observed exactly once.  Missing totals, repeated or
        non-advancing pages, provider errors and cap overflow remain explicit incomplete
        evidence rather than being misreported as an empty/full history.
        Private dialog mode follows the same pagination proof through the declared total;
        it preserves UI media proxying and does not alter the bounded evidence/MCP contract.
        """
        try:
            if ((cap is not None and type(cap) is not int)
                    or (page_size is not None and type(page_size) is not int)):
                raise ValueError("comment snapshot bounds must be integers")
            maximum = self.UI_COMMENT_CAP if _for_ui else min(
                self.COMMENT_SNAPSHOT_CAP,
                max(1, cap if cap is not None else self.COMMENT_SNAPSHOT_CAP),
            )
            size = 100 if _for_ui else min(
                self.COMMENT_SNAPSHOT_PAGE_SIZE,
                maximum,
                max(1, page_size if page_size is not None
                    else self.COMMENT_SNAPSHOT_PAGE_SIZE),
            )
        except (TypeError, ValueError):
            return {
                "key": str(key or "").strip().upper(), "total": None,
                "returned": 0, "pages": 0, "complete": False, "hasMore": True,
                "remaining": None, "comments": [], "incompleteReason": "invalid_bounds",
            }
        start = 0
        total = None
        rows = []
        seen_ids = set()
        pages = 0
        reason = ""
        error = ""
        started = time.monotonic()
        processing_seconds = 0
        used_bytes = 2
        fence = self.cache.fence() if _for_ui else None
        try:
            while maximum is None or len(rows) < maximum:
                if _for_ui:
                    resource_pressure.check()
                    if time.monotonic() - started >= self.UI_COMMENT_COLLECTION_SECONDS:
                        reason = "collection_deadline"
                        break
                    if processing_seconds >= self.UI_COMMENT_SECONDS:
                        reason = "time_budget"
                        break
                data = self.provider.get_json(
                    f"/rest/api/2/issue/{key}/comment",
                    params={"startAt": start, "maxResults": min(size, maximum - len(rows)) if maximum is not None else size,
                            "orderBy": "-created", "expand": "renderedBody"},
                ) or {}
                if _for_ui and self._looks_anonymous(data):
                    raise SessionExpired("Jira 댓글 응답이 익명 세션을 나타냅니다.")
                if not isinstance(data, dict):
                    reason = "invalid_page"
                    break
                page_start = data.get("startAt")
                page_total = data.get("total")
                if type(page_start) is not int or page_start != start:
                    reason = "non_advancing"
                    break
                if type(page_total) is not int or page_total < 0:
                    reason = "total_missing"
                    break
                if total is None:
                    total = page_total
                elif page_total != total:
                    reason = "total_changed"
                    break
                raw_page = data.get("comments")
                if not isinstance(raw_page, list) or any(
                        not isinstance(comment, dict) for comment in raw_page):
                    reason = "invalid_page"
                    break
                pages += 1
                duplicate = False
                processing_started = time.monotonic()
                for comment in raw_page:
                    if _for_ui:
                        resource_pressure.check()
                        if processing_seconds + time.monotonic() - processing_started >= self.UI_COMMENT_SECONDS:
                            reason = "time_budget"
                            break
                    comment_id = str(comment.get("id") or "")
                    if not comment_id or comment_id in seen_ids:
                        duplicate = True
                        break
                    seen_ids.add(comment_id)
                    row = self._project_comment_row(comment, proxy_media=_for_ui)
                    if _for_ui:
                        row_bytes = encoded_size(row) + 1
                        if used_bytes + row_bytes > self.UI_COMMENT_MAX_BYTES:
                            reason = "byte_budget"
                            break
                        used_bytes += row_bytes
                    rows.append(row)
                    if _for_ui and row.get("bodyTooLarge"):
                        reason = "comment_too_large"
                        break
                    if maximum is not None and len(rows) >= maximum:
                        break
                processing_seconds += time.monotonic() - processing_started
                if duplicate:
                    reason = "duplicate_page"
                    break
                if reason:
                    break
                next_start = start + len(raw_page)
                if next_start >= total:
                    start = next_start
                    break
                if not raw_page or next_start <= start:
                    reason = "non_advancing"
                    break
                start = next_start
            if not reason:
                if total is None:
                    reason = "total_missing"
                elif maximum is not None and total > maximum:
                    reason = "cap_exceeded"
                elif len(rows) != total or start < total:
                    reason = "coverage_mismatch"
        except Exception as exc:
            if _for_ui and (isinstance(exc, (SessionExpired, PermissionDenied, PermissionError))
                            or getattr(exc, "status", None) in (403, 404)):
                if not isinstance(exc, SessionExpired):
                    self.cache.forget_prefixes((f"comments:{self.env}:{key}",), fence=fence)
                raise
            reason = "resource_pressure" if isinstance(exc, ResourceBusy) else "provider_error"
            error = str(exc)[:300]
        complete = not reason and total is not None and len(rows) == total
        remaining = max(0, total - len(rows)) if type(total) is int else None
        return {
            "key": str(key or "").strip().upper(),
            "total": total,
            "returned": len(rows),
            "pages": pages,
            "complete": complete,
            "hasMore": not complete,
            "remaining": remaining,
            "comments": self._comment_source_links(rows, key) if _for_ui else rows,
            **({"nextStartAt": len(rows)} if _for_ui and not complete else {}),
            **({"incompleteReason": reason} if reason else {}),
            **({"error": error} if error else {}),
        }

    def ticket_children_snapshot(self, key, *, cap=None):
        """Return one fresh, cardinality-proven direct-child snapshot.

        ``ticket_children`` is a UI/cache API and intentionally tolerates stale rows and a
        display cap. Relative mutation-target resolution needs a different boundary: fetch
        the parent relationship from Jira now, open every exact child identity through
        bounded key batches, and expose incomplete coverage instead of treating a partial
        list as the full sibling set.
        """
        parent_key = str(key or "").strip().upper()

        def failed(reason, *, parent_type="", expected=(), returned=0, total=None, error=""):
            expected_rows = [str(value or "").strip().upper() for value in expected]
            return {
                "contract": "jira-direct-children-snapshot.v1",
                "parentKey": parent_key,
                "parentType": parent_type or "Unknown",
                "children": [],
                "expectedKeys": expected_rows,
                "returned": int(returned or 0),
                "total": int(total) if type(total) is int and total >= 0 else len(expected_rows),
                "complete": False,
                "remaining": None,
                "incompleteReason": reason,
                **({"error": str(error)[:300]} if error else {}),
            }

        if (not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}-\d+", parent_key)
                or (cap is not None and type(cap) is not int)):
            return failed("invalid_request")
        maximum = min(self.DIRECT_CHILD_SNAPSHOT_CAP,
                      max(1, cap if cap is not None else self.DIRECT_CHILD_SNAPSHOT_CAP))
        fields = "summary,status,issuetype,parent,assignee,updated,subtasks"
        try:
            parent = self.provider.get_json(
                f"/rest/api/2/issue/{parent_key}", params={"fields": fields},
            ) or {}
        except Exception as exc:
            return failed("parent_read_failed", error=exc)
        if not isinstance(parent, dict):
            return failed("invalid_parent")
        # Never fill a missing provider identity from the requested path.  The exact key is
        # part of the relationship authority, not a display convenience.
        returned_parent = str(parent.get("key") or "").strip().upper()
        if returned_parent != parent_key:
            return failed("wrong_parent")
        parent_fields = parent.get("fields")
        if not isinstance(parent_fields, dict):
            return failed("invalid_parent")
        parent_type = str((parent_fields.get("issuetype") or {}).get("name") or "").strip()
        if not parent_type:
            return failed("invalid_parent")

        expected_keys = []
        raw_by_key = {}
        try:
            if parent_type.casefold() == "epic":
                start = 0
                total = None
                while start < maximum:
                    # Mutation target resolution is deliberately fresh and authoritative.  A
                    # normalized snapshot is correct for UI pagination but may predate the write
                    # whose target set we are about to approve.
                    data = self._legacy_search_issues_page(
                        f'"Epic Link" = {parent_key}', fields=fields, light=False,
                        start_at=start, max_results=min(50, maximum - start),
                        write_through=False) or {}
                    if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
                        return failed("invalid_page", parent_type=parent_type,
                                      expected=expected_keys, total=total)
                    page_total = data.get("total")
                    if type(page_total) is not int or page_total < 0:
                        return failed("total_missing", parent_type=parent_type,
                                      expected=expected_keys)
                    if total is None:
                        total = page_total
                    elif total != page_total:
                        return failed("total_changed", parent_type=parent_type,
                                      expected=expected_keys, total=total)
                    if total > maximum:
                        return failed("cap_exceeded", parent_type=parent_type,
                                      expected=expected_keys, total=total)
                    batch = data["issues"]
                    if not batch and start < total:
                        return failed("non_advancing", parent_type=parent_type,
                                      expected=expected_keys, total=total)
                    for raw in batch:
                        child_key = str((raw or {}).get("key") or "").strip().upper()
                        if (not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}-\d+", child_key)
                                or child_key in raw_by_key):
                            return failed("duplicate_or_invalid_child", parent_type=parent_type,
                                          expected=expected_keys, total=total)
                        expected_keys.append(child_key)
                        raw_by_key[child_key] = raw
                    start += len(batch)
                    if start >= total:
                        break
                if total != len(expected_keys):
                    return failed("coverage_mismatch", parent_type=parent_type,
                                  expected=expected_keys, returned=len(raw_by_key), total=total)
            else:
                subtasks = parent_fields.get("subtasks")
                if not isinstance(subtasks, list):
                    return failed("invalid_parent_children", parent_type=parent_type)
                for row in subtasks:
                    child_key = str((row or {}).get("key") or "").strip().upper()
                    if (not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}-\d+", child_key)
                            or child_key in expected_keys):
                        return failed("duplicate_or_invalid_child", parent_type=parent_type,
                                      expected=expected_keys)
                    expected_keys.append(child_key)
                if len(expected_keys) > maximum:
                    return failed("cap_exceeded", parent_type=parent_type,
                                  expected=expected_keys, total=len(expected_keys))
                for offset in range(0, len(expected_keys), self.ISSUE_BATCH):
                    chunk = expected_keys[offset:offset + self.ISSUE_BATCH]
                    if not chunk:
                        continue
                    data = self._legacy_search_issues_page(
                        "key in (%s)" % ",".join(chunk), fields=fields, light=False,
                        start_at=0, max_results=len(chunk), write_through=False) or {}
                    issues = data.get("issues") if isinstance(data, dict) else None
                    if (not isinstance(issues, list) or type(data.get("total")) is not int
                            or data.get("total") != len(chunk) or len(issues) != len(chunk)):
                        return failed("coverage_mismatch", parent_type=parent_type,
                                      expected=expected_keys, returned=len(raw_by_key),
                                      total=len(expected_keys))
                    for raw in issues:
                        child_key = str((raw or {}).get("key") or "").strip().upper()
                        if child_key not in chunk or child_key in raw_by_key:
                            return failed("wrong_or_duplicate_child", parent_type=parent_type,
                                          expected=expected_keys, returned=len(raw_by_key),
                                          total=len(expected_keys))
                        raw_by_key[child_key] = raw
        except Exception as exc:
            return failed("provider_error", parent_type=parent_type,
                          expected=expected_keys, returned=len(raw_by_key),
                          total=len(expected_keys), error=exc)

        children = []
        for child_key in expected_keys:
            raw = raw_by_key.get(child_key)
            child_fields = (raw or {}).get("fields") if isinstance(raw, dict) else None
            if not isinstance(child_fields, dict):
                return failed("invalid_child", parent_type=parent_type,
                              expected=expected_keys, returned=len(children),
                              total=len(expected_keys))
            status = child_fields.get("status") or {}
            category = _norm_cat((status.get("statusCategory") or {}).get("key"))
            summary = str(child_fields.get("summary") or "").strip()
            issue_type = str((child_fields.get("issuetype") or {}).get("name") or "").strip()
            status_name = str(status.get("name") or "").strip()
            if category not in {"todo", "inprogress", "done"} \
                    or not summary or not issue_type or not status_name:
                return failed("invalid_child", parent_type=parent_type,
                              expected=expected_keys, returned=len(children),
                              total=len(expected_keys))
            assignee = child_fields.get("assignee") or {}
            children.append({
                "key": child_key, "summary": summary, "status": status_name,
                "statusCategory": category, "type": issue_type,
                "parentKey": parent_key,
                "assignee": (real_name(assignee.get("displayName") or assignee.get("name"))
                             if assignee else None),
                "assigneeId": assignee.get("name") if assignee else None,
                "updated": child_fields.get("updated") or None,
            })
        return {
            "contract": "jira-direct-children-snapshot.v1",
            "parentKey": parent_key,
            "parentType": parent_type,
            "children": children,
            "expectedKeys": expected_keys,
            "returned": len(children),
            "total": len(expected_keys),
            "complete": True,
            "remaining": 0,
        }

    # ── 범용 단일 리소스 (env 무관 — /api/issue·/api/epic 리소스 엔드포인트용) ──
    def issue_detail(self, key):
        """단일 티켓 상세 노드(요약·타입·상태·일정·SP + Sub-Task). 없으면 None."""
        raw = self.get_issue(key)
        return _display_node(raw, self.s.sp_field_id, with_subs=True) if raw else None

    def issue_comments(self, key, limit=5, *, fresh_after=None):
        """단일 티켓 코멘트 — mock/local/prod 동일 형태.
        본인 댓글 판정(mine)은 **캐시 밖**에서 매번 세션 사용자로 매긴다 — 캐시에 구우면 세션이
        아직 없던 순간의 값이 굳는다. 프론트는 이 서버 판정(mine)을 그대로 믿는다(수정/삭제 노출)."""
        rows = (self._issue_comments(key, limit, fresh_after=fresh_after) if fresh_after is not None
                else self._issue_comments(key, limit))
        me = ((self.current_user() or {}).get("id") or "").strip().lower()
        return [dict(c, mine=bool(me) and (c.get("authorId") or "").strip().lower() == me) for c in rows]

    # ── 쓰기(편집) — 코멘트 작성/수정/삭제 + 첨부 업로드 ────────────────────
    # 앱 최초의 쓰기 경로. body 는 **Jira wiki markup**(라우트에서 markdown→wiki 변환 후 전달).
    # 성공 시 해당 티켓 캐시를 비워 다음 조회가 최신을 읽게 한다. XSRF 는 provider 가 처리.
    def _reprime(self, key, *, comments=False):
        """비운 캐시를 **쓰기 우선순위로 즉시 다시 채운다**.

        비우기만 하면 다음 조회가 일반 우선순위로 줄을 서고, 앞에 읽기가 밀려 있으면 글은
        올라갔는데 화면이 한참 그대로다 — 사용자에겐 실패한 것과 같다. 쓰기와 그 반영은
        한 묶음으로 다뤄야 한다. 실패해도 조용히 넘어간다(다음 조회가 어차피 받아 온다).
        """
        def job():
            try:
                with write_upstream():
                    self.get_issue(key)
                    self._get_issue_view(key)
                    if comments:
                        self._issue_comments(key)
            except Exception:
                pass
        self._submit_bg(("reprime", key, bool(comments)), job)

    def invalidate_ticket_all(self, key):
        """이 티켓과 관련된 **모든 파생 캐시**를 비운다 — 좌하단 강제 새로고침용.
        (출력 형태가 바뀌는 배포 뒤엔 SWR 이 옛 결과를 계속 내주므로, 사용자가 이걸로 한 번에
        털 수 있어야 한다. 예: 하위 표시 상한 20→300 배포 후에도 옛 20 개 캐시가 남아 보이던 문제.)
        prefix 삭제라 epic_children:{key} 는 :light 변형까지 함께 지워진다."""
        env = self.env
        parent_key, epic_key = self._lineage_of(key)      # 그룹 형제 캐시(부모/Epic)까지 함께 털기 위해
        for pfx in ("issue", "issueL", "issueview", "comments", "children", "siblings",
                    "ancestors", "related", "timeline", "attachments", "documents",
                    "remotelinks", "epic_children", "changelog", "editmeta"):
            self.cache.invalidate(f"{pfx}:{env}:{key}")
        self._invalidate_epic_metadata(key)
        self._invalidate_direct_child_views(key, membership=True)
        self._invalidate_lineage(parent_key, epic_key)    # 형제 목록은 그룹(부모/Epic)별 공유 캐시
        self._record_mutation(MutationEvent("refresh", key, parent_key=parent_key,
                                            epic_key=epic_key))
        self._reprime(key, comments=True)
        return {"ok": True}

    def _invalidate_ticket(self, key, *, comments=False, attachments=False,
                           links=False, documents=False):
        # 부모/Epic 은 **비우기 전에** 읽어 둔다 — 아래에서 issueL:/issue: 를 비우면 못 읽는다.
        parent_key, epic_key = self._lineage_of(key)
        if comments:
            self.cache.invalidate(f"comments:{self.env}:{key}")
        if attachments:
            self.cache.invalidate(f"issue:{self.env}:{key}")        # attachment 필드가 여기 캐시됨
            self.cache.invalidate(f"attachments:{self.env}:{key}")
        if links:
            self.cache.invalidate(f"issue:{self.env}:{key}")        # issuelinks 필드가 여기 캐시됨
            self.cache.invalidate(f"related:{self.env}:{key}")
        if documents:
            self.cache.invalidate(f"remotelinks:{self.env}:{key}")
            self.cache.invalidate(f"documents:{self.env}:{key}")
        # 본문/상태/댓글은 화면이 곧바로 다시 그린다 → 미리 채워 둔다(위 주석 참고).
        self.cache.invalidate(f"issueview:{self.env}:{key}")
        self.cache.invalidate(f"issueL:{self.env}:{key}")           # 경량 이슈 캐시도 함께(뱃지·형제·자식)
        # 전체 이슈 원본도 비운다 — **계보(ancestors)** 는 get_issue(=issue: 캐시)의 fields 로
        # 조상(Epic Link/parent)을 읽는다. 이걸 안 비우면 소속 Epic 을 바꿔도 옛 원본을 읽어
        # 계보가 안 바뀌고, 새 Epic 요약을 못 찾아 뱃지가 키로 뜬다(방금 그 버그).
        self.cache.invalidate(f"issue:{self.env}:{key}")
        self._invalidate_epic_metadata(key)
        # 계보(조상/형제) 조립결과도 비운다 — _swr 로 따로 캐시되기 때문.
        self.cache.invalidate(f"ancestors:{self.env}:{key}")
        self.cache.invalidate(f"mentionctx:{self.env}:{key}")   # 담당/보고/댓글 변화 → @멘션 기본목록도 낡음
        # 형제/부모 파생 — 형제 목록은 **그룹(부모/Epic)별 공유 캐시**(각 티켓별 아님)라 그룹 키
        # 하나만 비우면 형제 전원의 뷰가 갱신된다. 하위(subtask)가 바뀌면 부모의 진척·하위목록도 함께.
        self._invalidate_lineage(parent_key, epic_key)
        # 상태·담당·해결 이력 파생 뷰 — 전이/담당변경이 이력을 바꾸면 타임라인이 낡는다(저렴하게 재조립).
        self.cache.invalidate(f"changelog:{self.env}:{key}")
        self.cache.invalidate(f"timeline:{self.env}:{key}")
        # 상위 피커 후보 풀 — 이 티켓의 소속 Epic/요약이 바뀌면 후보 목록도 낡는다(길게 캐시하므로 명시 무효화).
        self.cache.invalidate("epic_cand:")
        self.cache.invalidate("epic_options:")
        # 내 Task 사람별/Epic별 분할 목록(mt:) — 마감·소속 Epic·상태 등이 바뀌면 어느 버킷/Epic에
        # 드는지가 달라지므로 함께 비운다(뷰모드 체크박스 경량 무효화 경로는 이 메서드를 안 탄다).
        self.cache.invalidate("mt:")
        self._reprime(key, comments=comments)

    def _invalidate_epic_metadata(self, key):
        """Invalidate one exact Epic metadata row, never similarly-prefixed issue keys."""
        normalized = str(key or "").strip().upper()
        if normalized:
            self.cache.invalidate_keys([f"epicmeta:{self.env}:{normalized}"])

    def _invalidate_people_views(self):
        """담당자 변경·상태 전이는 **인력별 집계**(워크로드·활동)를 바꾼다. 이 뷰들은 사람(사번)으로
        캐시되고 한 번의 담당변경이 두 사람(전/후 담당)에 걸쳐 영향을 주므로, 프리픽스째 비운다
        (heavy 재조립이지만 1인 로컬 앱에선 전이 빈도가 낮고 다음 폴링에서 SWR 로 채워진다)."""
        self.cache.invalidate("workload:")
        self.cache.invalidate("workload_bucket:")
        self.cache.invalidate("activity:")
        # 내 Task 의 사람별 분할 목록(mt:)도 담당/상태 변경에 낡는다 — 프리픽스째 비운다
        # (다음 조회에서 사람별로 다시 받아 캐시된다).
        self.cache.invalidate("mt:")

    def _invalidate_ticket_content(self, key, *, comments=False):
        """**본문/코멘트 내용만** 바뀌는 편집(뷰 모드 체크박스 토글 등)용 경량 무효화.
        계보·형제·이력·상위피커 후보풀은 안 건드리고 재조회(reprime)도 하지 않는다 —
        프론트가 이미 낙관적으로 반영했고, 다음 조회 때 캐시가 최신을 lazy 로 받으면 충분하다.
        (체크박스 하나 뒤집는데 epic_cand:/ancestors/timeline 까지 통째로 비우는 건 과하다.)"""
        self.cache.invalidate(f"issue:{self.env}:{key}")       # description 원본 필드
        self.cache.invalidate(f"issueview:{self.env}:{key}")   # 렌더된 본문 뷰
        if comments:
            self.cache.invalidate(f"comments:{self.env}:{key}")

    def _lineage_of(self, key):
        """이 티켓의 (부모키, Epic키). subtask 는 parent, Story/Task 는 Epic Link 를 가진다.
        보통 방금 본 티켓이라 캐시 히트(경량) — 미스면 light 1회 조회로 확실히 부모를 찾는다
        (부모/Epic 은 상태변경으로 안 바뀌므로 결과가 안전하다). **무효화 전에** 불러야 한다."""
        try:
            f = self.get_issue_light(key).get("fields") or {}
        except Exception:
            return None, None
        return (f.get("parent") or {}).get("key"), f.get(self.s.epic_link_field_id)

    def _invalidate_lineage(self, parent_key, epic_key):
        """하위/구성원 하나가 바뀌면 **부모/Epic 파생 캐시**도 낡는다 — 함께 비운다.
        형제 목록은 부모(subtask)·Epic(Story/Task)별로 **공유 캐시**되므로(각 티켓별이 아니라)
        그룹 키 하나만 비우면 형제 전원의 뷰가 갱신된다."""
        env = self.env
        # Sub-Task 자체에는 Epic Link가 없으므로 부모 Task에서 한 단계 올려 WBS Epic 트리도
        # 갱신한다. 보통 issueL hit라 상류 요청은 발생하지 않는다.
        if parent_key and not epic_key:
            try:
                _unused_parent, epic_key = self._lineage_of(parent_key)
            except Exception:
                epic_key = None
        if parent_key:
            # 부모의 진척·하위목록·원본(subtasks 필드)·형제 그룹 — 하위 상태변경/추가가 다 여기 반영된다.
            for pfx in ("issue", "issueL", "issueview", "children"):
                self.cache.invalidate(f"{pfx}:{env}:{parent_key}")
            self.cache.invalidate(f"siblings:{env}:sub:{parent_key}")
            self.cache.invalidate(f"timeline:{env}:{parent_key}")
            self._invalidate_direct_child_views(parent_key)
            self._reprime(parent_key)               # 부모 진척/뷰를 백그라운드로 즉시 재조회
        if epic_key:
            # Epic 자식 목록(형제·롤업 진척이 공유) — 구성원 상태/소속이 바뀌면 Epic 진척·형제뷰가 낡는다.
            self.cache.invalidate(f"epic_children:{env}:{epic_key}")
            self.cache.invalidate(f"siblings:{env}:epic:{epic_key}")
            self.cache.invalidate(f"timeline:{env}:{epic_key}")
            self._invalidate_direct_child_views(epic_key)

    def _invalidate_direct_child_views(self, parent_key, *, membership=False):
        """Invalidate consumers of one parent membership without over-invalidating the IDs.

        Status/summary/assignee edits keep ``childkeys`` because the relationship did not change;
        create/delete/move callers opt into ``membership=True``. Derived dialog/VIT/WBS projections
        are always rebuilt from the shared membership plus the freshly invalidated ``issueL`` row.
        """
        parent_key = str(parent_key or "").strip().upper()
        if not parent_key:
            return
        if membership:
            self.cache.invalidate(self._direct_child_cache_key(parent_key))
            # Compatibility cache used by older Epic readers; keeping it would immediately
            # repopulate the new membership with the pre-mutation row set.
            self.cache.invalidate(f"epic_children:{self.env}:{parent_key}")
        for prefix in ("children", "vit_tree", "epic_tree", "epic_issues"):
            self.cache.invalidate(f"{prefix}:{self.env}:{parent_key}")
        self.cache.invalidate(f"vit_build:{self.env}")

    # ── 편집 ──────────────────────────────────────────────────────────
    # **무엇을 고칠 수 있는지는 Jira 가 정한다.** 우리가 추측하면(예: 담당자면 다 된다) 화면은
    # 열어 놓고 저장에서 거절당한다. editmeta 는 "지금 이 사용자가 이 이슈에서 편집 가능한
    # 필드" 만 돌려주므로, 그 목록에 없는 필드는 아예 편집 UI 를 열지 않는다.
    # 캐시하지 않는다 — 상태가 바뀌면(워크플로 속성) 편집 가능 필드도 바뀐다.
    EDITABLE = {"summary", "description", "priority", "assignee", "reporter", "duedate",
                "labels", "components", "issuetype", "epic"}

    def editmeta(self, key, *, strict=False):
        """편집 가능한 필드 → {필드id: {name, type, required, operations, allowedValues}}.
        UI 기본 조회는 실패 시 닫고, 쓰기/MCP의 strict 조회는 실패 원인을 보존한다."""
        try:
            data = self.provider.get_json(f"/rest/api/2/issue/{key}/editmeta") or {}
            if strict and (not isinstance(data, dict) or not isinstance(data.get("fields"), dict)):
                raise UpstreamUnavailable("Jira 편집 항목 응답이 불완전합니다.")
        except SessionExpired:
            raise
        except Exception:
            if strict:
                raise
            return {}
        out = {}
        for fid, f in (data.get("fields") or {}).items():
            if fid == "reporter" and not self.can_modify_reporter(key):
                continue
            sch = f.get("schema") or {}
            typ = (sch.get("type") or "").lower()
            if typ == "array":
                typ = (sch.get("items") or "").lower() + "[]"
            out[fid] = {
                "id": fid, "name": f.get("name") or fid, "type": typ,
                "required": bool(f.get("required")),
                "operations": f.get("operations") or [],
                "allowedValues": [{"id": str(v.get("id") or ""),
                                   "name": v.get("name") or v.get("value") or ""}
                                  for v in (f.get("allowedValues") or [])],
            }
        return out

    def can_modify_reporter(self, key):
        """Jira's issue-scoped permission, independent of LTM's manager/owner role.

        Do not cache permission grants: session or workflow changes must take effect on save.
        Jira 8.20 returns both modern and deprecated permission keys.
        """
        try:
            data = self.provider.get_json("/rest/api/2/mypermissions", params={"issueKey": key}) or {}
            permissions = data.get("permissions") or {}
            permission = permissions.get("MODIFY_REPORTER") or next(
                (value for value in permissions.values() if value.get("key") == "MODIFY_REPORTER"), {})
            return permission.get("havePermission") is True
        except (SessionExpired, UpstreamUnavailable):
            raise
        except Exception:
            return False

    @ordered_ticket_mutation
    def update_fields(self, key, fields):
        """필드 수정(PUT /issue). fields 는 Jira 형식 그대로 — 변환은 라우트가 한다."""
        fields = fields or {}
        if "reporter" in fields:
            try:
                metadata = self.editmeta(key, strict=True)
            except (UpstreamUnavailable, UpstreamError) as exc:
                if isinstance(exc, UpstreamError) and exc.status < 500:
                    raise
                error_type = MutationPreflightBusy if isinstance(exc, UpstreamBusy) else MutationPreflightUnavailable
                raise error_type("보고자 편집 권한을 확인하지 못했습니다. 같은 요청으로 다시 시도해 주세요.") from exc
            if "reporter" not in metadata:
                raise PermissionDenied(f"/rest/api/2/issue/{key}", "이 Jira 티켓의 보고자를 변경할 권한이 없습니다.")
        relationship_change = any(
            field in fields for field in ("parent", self.s.epic_link_field_id))
        old_parent, old_epic = self._lineage_of(key) if relationship_change else (None, None)
        self.provider.put_json(f"/rest/api/2/issue/{key}", {"fields": fields})
        self._invalidate_ticket(key)
        new_parent, new_epic = old_parent, old_epic
        if "parent" in fields:
            parent_value = fields.get("parent")
            new_parent = (parent_value or {}).get("key") if isinstance(parent_value, dict) else None
        if self.s.epic_link_field_id in fields:
            epic_value = fields.get(self.s.epic_link_field_id)
            new_epic = ((epic_value or {}).get("key") if isinstance(epic_value, dict)
                        else epic_value) or None
        if relationship_change:
            for parent_key in {value for value in (old_parent, new_parent) if value}:
                self._invalidate_direct_child_views(parent_key, membership=True)
                self.cache.invalidate(f"issue:{self.env}:{parent_key}")
                self.cache.invalidate(f"issueL:{self.env}:{parent_key}")
                self.cache.invalidate(f"siblings:{self.env}:sub:{parent_key}")
            for epic_key in {value for value in (old_epic, new_epic) if value}:
                self._invalidate_direct_child_views(epic_key, membership=True)
                self.cache.invalidate(f"siblings:{self.env}:epic:{epic_key}")
        # 담당자를 이 경로로 바꾸기도 한다(필드 편집기) → 워크로드/활동 집계도 갱신.
        if isinstance(fields, dict) and "assignee" in fields:
            self._invalidate_people_views()
        self._record_mutation(MutationEvent(
            "fields", key,
            changed_fields=tuple(str(field) for field in fields.keys()),
            parent_key=new_parent, epic_key=new_epic))
        return {"ok": True}

    def toggle_description_checkbox(self, key, index, checked, cbid=None):
        """본문(description)의 대상 체크박스를 checked 상태로 토글하고 저장한다.

        사내 Jira(JEDITOR)는 체크박스를 원문에 `<input … type="checkbox">` HTML 로 저장한다.
        그래서 wiki 변환을 거치지 않고 **원문을 그대로 받아 그 체크박스 하나만 뒤집어** PUT 한다
        (나머지 서식은 손대지 않는다 — 최소 변경). id 우선 + index 폴백으로 대상을 짚는다.
        ★ 캐시 아닌 **최신 원문**을 provider 로 직접 읽는다(description 만) — 그 사이 다른 변경을 덮어쓰지 않게."""
        raw = self.provider.get_json(f"/rest/api/2/issue/{key}", params={"fields": "description"}) or {}
        body = (raw.get("fields") or {}).get("description") or ""
        new_body = _set_checkbox(body, index, checked, cbid=cbid)
        if new_body is None:
            raise ValueError("본문에서 해당 체크박스를 찾지 못했습니다.")
        self.provider.put_json(f"/rest/api/2/issue/{key}",
                               {"fields": {"description": new_body}})
        # 체크박스 하나만 바뀌었다 — 본문 캐시만 비운다(계보·후보풀·이력·재조회는 불필요).
        self._invalidate_ticket_content(key)
        self._record_mutation(MutationEvent("description", key,
                                            changed_fields=("description",)))
        return {"ok": True}

    def toggle_comment_checkbox(self, key, comment_id, index, checked, cbid=None):
        """코멘트의 대상 체크박스를 토글하고 저장한다(본문과 같은 원리 — id 우선 + index 폴백).
        대상 댓글의 최신 원문만 조회한다."""
        from app.jira.comment_detail import read_raw_comment
        comment = read_raw_comment(self, key, comment_id)
        body = (comment or {}).get("body") or ""
        new_body = _set_checkbox(body, index, checked, cbid=cbid)
        if new_body is None:
            raise ValueError("코멘트에서 해당 체크박스를 찾지 못했습니다.")
        self.provider.put_json(f"/rest/api/2/issue/{key}/comment/{comment_id}",
                               {"body": new_body})
        # 코멘트 체크박스 하나만 바뀌었다 — 코멘트 캐시만 비운다(경량, 재조회 없음).
        self._invalidate_ticket_content(key, comments=True)
        self._record_mutation(MutationEvent("comment", key,
                                            changed_fields=("comment",)))
        return {"ok": True}

    OPTIONS_TTL = 1800          # 우선순위·컴포넌트는 거의 안 바뀐다
    # Epic/Task 후보 **기반 목록**(200건 검색) — q 필터는 파이썬에서 하므로 목록 자체는 재사용.
    # 새 Task 생성·Epic Link/Epic 편집이 'epic_cand:'/'epic_options:' 프리픽스로 명시 무효화하므로
    # TTL 만료에 기대지 않는다 → 길게(6h) 잡아 반복 상류 검색을 없앤다.
    EPIC_LIST_TTL = 6 * 3600

    def priorities(self):
        def do():
            return [{"id": str(x.get("id")), "name": x.get("name") or ""}
                    for x in (self.provider.get_json("/rest/api/2/priority") or [])]
        try:
            return self.cache.get_or_set(f"priorities:{self.env}", self.OPTIONS_TTL, do)[0]
        except (SessionExpired, UpstreamUnavailable):
            raise
        except Exception:
            return []

    def issue_types(self):
        """이 인스턴스의 **전역** 이슈 타입 — [{name, subtask}]. 이름은 인스턴스마다 다르므로
        **subtask 플래그**로 갈라야 한다(우리 world 는 'Sub-Task', 다른 곳은 '하위 작업').
        ※ 전역 목록이라 prod 에선 전사 타입이 다 섞인다 — 생성 UI 는 project_issue_types 를 써라."""
        def do():
            return [{"name": x.get("name") or "", "subtask": bool(x.get("subtask"))}
                    for x in (self.provider.get_json("/rest/api/2/issuetype") or [])]
        try:
            return self.cache.get_or_set(f"issuetypes:{self.env}", self.OPTIONS_TTL, do)[0]
        except (SessionExpired, UpstreamUnavailable):
            raise
        except Exception:
            return []

    def project_issue_types(self):
        """이 **프로젝트에서 실제로 만들 수 있는** 이슈 타입 — createmeta 기반.
        전역 /issuetype 은 전사 타입까지 섞여 나와(prod), DL 에 없는 낯선 타입이 생성창에 뜬다.
        createmeta 가 비었거나 막히면(구버전·권한·mock) 전역 목록으로 폴백한다."""
        def do():
            pk = self.s.project_key
            try:
                data = self.provider.get_json(
                    "/rest/api/2/issue/createmeta",
                    params={"projectKeys": pk, "expand": "projects.issuetypes"}) or {}
                projs = data.get("projects") or []
                for pr in projs:
                    if (pr.get("key") or "") == pk or len(projs) == 1:
                        its = pr.get("issuetypes") or []
                        if its:
                            return [{"name": x.get("name") or "", "subtask": bool(x.get("subtask"))}
                                    for x in its]
            except (SessionExpired, UpstreamUnavailable):
                raise
            except Exception:
                pass
            return [{"name": x.get("name") or "", "subtask": bool(x.get("subtask"))}
                    for x in (self.provider.get_json("/rest/api/2/issuetype") or [])]
        try:
            return self.cache.get_or_set(f"projtypes:{self.env}", self.OPTIONS_TTL, do)[0]
        except (SessionExpired, UpstreamUnavailable):
            raise
        except Exception:
            return self.issue_types()

    def create_fields(self, issue_type, *, strict=False, project_key=None):
        """이 project·issue type에서 **생성 시 실제로 설정 가능한** field metadata.

        custom field id는 Jira instance마다 다르다. `/field`의 전역 목록에 존재한다는 이유만으로
        create payload에 넣으면, 해당 project의 create screen에 없는 field는 Jira가
        ``cannot be set``으로 거절한다. 따라서 `createmeta`의 issue type별 fields만 신뢰한다.
        """
        itype = (issue_type or "").strip()
        project_key = project_key or self.s.project_key
        if not itype:
            if strict:
                raise ValueError("생성할 실제 issue_type 이름이 필요합니다.")
            return {}

        def do():
            data = self.provider.get_json(
                "/rest/api/2/issue/createmeta",
                params={"projectKeys": project_key, "issuetypeNames": itype,
                        "expand": "projects.issuetypes.fields"}) or {}
            if not isinstance(data, dict):
                raise UpstreamUnavailable("Jira 생성 항목 응답이 불완전합니다.")
            projects = data.get("projects")
            if strict and not isinstance(projects, list):
                raise UpstreamUnavailable("Jira 생성 항목 응답이 불완전합니다.")
            projects = projects or []
            project = next((p for p in projects if (p.get("key") or "") == project_key),
                           projects[0] if not strict and len(projects) == 1 else None)
            if not project:
                if strict:
                    raise UpstreamUnavailable("현재 프로젝트의 Jira 생성 항목을 확인할 수 없습니다.")
                return {}
            types = project.get("issuetypes") or []
            meta = next((t for t in types if (t.get("name") or "").casefold() == itype.casefold()),
                        types[0] if not strict and len(types) == 1 else None)
            fields = (meta or {}).get("fields")
            if strict and (not isinstance(fields, dict) or not fields
                           or any(not isinstance(value, dict) for value in fields.values())):
                raise UpstreamUnavailable("해당 issue_type의 Jira 생성 항목을 확인할 수 없습니다.")
            return fields or {}

        ck = f"createmeta:{self.env}:{project_key}:{itype.casefold()}"
        try:
            if strict:
                # Older display entries may be empty or use another sole type as fallback.
                return self.cache.get_or_set_strict(ck + ":strict", self.OPTIONS_TTL, do)[0]
            return self.cache.get_or_set(ck, self.OPTIONS_TTL, do)[0]
        except SessionExpired:
            raise
        except Exception:
            if strict:
                raise
            return {}

    @staticmethod
    def _is_epic_name_meta(field):
        """Jira Software의 Epic Name field인가.

        표시 name은 locale/관리자 설정의 영향을 받을 수 있어 plugin schema id를 우선한다.
        `issueFunction`처럼 우연히 같은 numeric id를 가진 전혀 다른 field는 통과시키지 않는다.
        """
        field = field or {}
        schema = field.get("schema") or {}
        custom = (schema.get("custom") or "").casefold()
        name = " ".join(str(field.get("name") or "").casefold().split())
        return "gh-epic-label" in custom or name in {"epic name", "epic 이름"}

    def epic_name_create_field(self, epic_type="Epic"):
        """Epic 생성 payload에 넣을 검증된 Epic Name field id. 없으면 ``None``.

        configured id가 `createmeta`에서 Epic Name으로 확인될 때만 사용하고, 다르면 metadata에서
        실제 field를 찾는다. prod에서 metadata를 확인하지 못한 경우에는 안전하게 생략한다.
        """
        fields = self.create_fields(epic_type)
        configured = getattr(self.s, "epic_name_field_id", None)
        if fields:
            if configured and configured in fields and self._is_epic_name_meta(fields[configured]):
                return configured
            found = next((fid for fid, meta in fields.items() if self._is_epic_name_meta(meta)), None)
            if found and found != configured:
                self._log_once("epic-name-field",
                               f"[fields] Epic Name field 보정: {configured or '(없음)'} -> {found}")
            return found
        # jira820 mock/local은 createmeta fields를 제공하지 않는 버전이 있다. 개발 환경에서만
        # 기존 mapping을 유지한다. prod는 검증되지 않은 custom field를 쓰기 payload에 넣지 않는다.
        if str(self.env).startswith(("mock", "local")):
            return configured
        return None

    def child_types(self, parent_key):
        """이 티켓 **밑에** 만들 수 있는 타입.

        Jira 의 계층은 Epic → 일반 이슈 → Sub-Task 셋뿐이다. 그래서 부모가 무엇인지가 곧
        답이다: Epic 밑은 일반 이슈(Sub-Task·Epic 제외), 일반 이슈 밑은 Sub-Task,
        Sub-Task 밑은 없다. 이름으로 판정하지 않는다 — 로케일·인스턴스마다 다르다.
        """
        b = self.ticket_badge(parent_key) or {}
        types = self.project_issue_types()          # 전사 타입이 아니라 **이 프로젝트** 것만
        if not types:
            return []
        raw = self.get_issue(parent_key) or {}
        it = ((raw.get("fields") or {}).get("issuetype") or {})
        if it.get("subtask"):
            return []                                   # Sub-Task 밑은 없다
        if (b.get("type") or "") == "Epic":
            return [t["name"] for t in types if not t["subtask"] and t["name"] != "Epic"]
        return [t["name"] for t in types if t["subtask"]]

    def desc_field_value(self, html):
        """에디터 HTML → description 필드에 저장할 값(형식이 환경마다 다르다).

        사내 **prod** 은 description 이 JEditor(HTML) 필드라 HTML 을 그대로(정화해) 넣어야 한다 —
        wiki 로 넣으면 화면에서 'h3.' 이 글자로 남고, 줄바꿈이 뭉치고, '<' 뒤가 태그로 먹혀 유실된다
        (실제 리포트된 버그). **mock/local(jira820)** 은 wiki 필드라 html_to_wiki 로 변환한다.
        settings.description_format('html'|'wiki')로 강제 지정 가능. 빈 입력은 None(설명 지움).
        """
        if not html:
            return None
        from app.content.editor_input import normalize_editor_html
        html = normalize_editor_html(html, getattr(self.s, "jira_base", ""))
        from app.content.wikihtml import html_to_wiki
        fmt = self._description_fmt()
        # HTML 모드: 태스크리스트를 먼저 **체크박스 문단**으로, 영역 구분선을 **'=== 제목 ==='
        # 문단**으로 편다(안 그러면 태스크리스트는 불릿·빈 span 으로 어긋나고, 구분선은 정화 때
        # sec-title-node class 가 떨어져 그냥 <div> 로 남아 '=== ===' 표식이 사라진다).
        # wiki 모드는 html_to_wiki 가 이미 둘 다 같은 형태로 바꾼다.
        if fmt == "html":
            return serialize_jira_html(flatten_mentions_html(flatten_section_titles(flatten_task_lists(html))))
        return html_to_wiki(html)

    def _description_fmt(self):
        fmt = (getattr(self.s, "description_format", "") or "").lower()
        return fmt if fmt in ("html", "wiki") else ("html" if self.env == "prod" else "wiki")

    def _description_edit_html(self, rendered_html):
        """표시 renderer가 color 매크로를 덜 풀어도 수정용 리치 HTML과 이미지 URL을 보존한다."""
        return lift_mentions_html(_repair_leaked_color_macros(rendered_html))

    def _comment_fmt(self):
        fmt = (getattr(self.s, "comment_format", "") or "").lower()
        return fmt if fmt in ("html", "wiki") else ("html" if self.env == "prod" else "wiki")

    def _mutation_actor_for(self, kind, mutation_id):
        """Reuse saved fingerprint evidence, including old actor fields, without identity lookup."""
        if not mutation_id:
            return None, None
        if self._mutation_receipts.scope != self.mutation_scope():
            raise ValueError("Jira 연결 설정이 변경되었습니다. 앱을 재시작한 뒤 원래 요청 결과를 확인해 주세요.")
        receipt = self._mutation_receipts.receipt(kind, mutation_id)
        if receipt:
            context = receipt.get("context")
            actor = context.get("actor") if isinstance(context, dict) else None
            self.assert_mutation_actor_identity(actor)
            return actor, receipt
        return self.mutation_actor_identity(), None

    def comment_field_value(self, html):
        """에디터 HTML → 코멘트 본문에 저장할 값. description 과 **같은 규칙**(comment_format).
        prod=HTML(정화) — 위키로 넣으면 인라인코드의 '(*)' 가 별 이모티콘으로 변환되고 '{{}}' 가
        글자로 샌다(리포트된 버그). mock/local(jira820)=wiki 라 html_to_wiki 로 변환한다."""
        if not html:
            return ""
        from app.content.editor_input import normalize_editor_html
        html = normalize_editor_html(html, getattr(self.s, "jira_base", ""))
        from app.content.wikihtml import html_to_wiki
        if self._comment_fmt() == "html":
            return serialize_jira_html(flatten_mentions_html(flatten_task_lists(html)))
        return html_to_wiki(html)

    def create_child(self, parent_key, itype, summary, priority=None,
                     duedate=None, assignee=None, components=None, description=None,
                     labels=None, mutation_id=None, parent_is_epic=None, before_write=None, write_fence=None):
        """하위/독립 티켓 생성. 부모가 Epic 이면 Epic Link 로, 일반 이슈면 parent(Sub-Task)로 잇는다.
        **parent_key 가 없으면(=None) Epic 없이 최상위 Task** 로 만든다('Epic 없음'/'사용자 VoC').

        생성 결과 키를 돌려준다. 실패는 그대로 올린다 — 조용히 삼키면 사용자는 만들어진 줄 안다.
        description 은 wiki 문자열(라우트가 html_to_wiki 로 변환해 넘긴다).
        """
        fields = {
            "project": {"key": self.s.project_key},
            "issuetype": {"name": itype},
            "summary": summary,
        }
        if description:
            fields["description"] = description
        if priority:
            fields["priority"] = {"name": priority}
        if duedate:
            fields["duedate"] = duedate
        if assignee:
            fields["assignee"] = {"name": assignee}
        if components:
            # 컴포넌트는 곧 **모듈**이다(이 프로젝트의 롤업 축). 비워 두면 새 티켓이 어느 모듈에도
            # 안 잡혀 WBS·워크로드에서 사라진다 — 화면이 부모 것을 기본값으로 채워 보낸다.
            # ('사용자 VoC' 는 모듈이 아닌 컴포넌트로, Epic 없이 이 값만 넣어 구분한다.)
            fields["components"] = [{"name": c} for c in components if c]
        if labels:
            # 라벨은 생성 시점에 넣을 수 있다(예전엔 만든 뒤 따로 PUT 해야 했다 — 왕복이 두 번이고
            # 중간에 실패하면 라벨 없는 티켓이 남았다). Jira 라벨엔 공백이 못 들어가 '_' 로 바꾼다.
            fields["labels"] = [str(x).strip().replace(" ", "_") for x in labels if str(x).strip()]
        if parent_key:
            # The UI already resolved this relation. Reusing it means an uncertain retry reaches
            # its receipt before any new Jira lookup can fail or classify the parent differently.
            # Legacy callers can omit it and keep the original best-effort lookup.
            is_epic = parent_is_epic
            if is_epic is None:
                b = self.ticket_badge(parent_key) or {}
                is_epic = (b.get("type") or "") == "Epic"
            if is_epic:
                fields[self.s.epic_link_field_id] = parent_key
            else:
                fields["parent"] = {"key": parent_key}
        return self._create_issue_fields(fields, parent_key=parent_key, mutation_id=mutation_id,
                                         before_write=before_write, write_fence=write_fence)

    def clone_ticket(self, key, summary, include_children, mutation_id):
        from app.jira.issue_clone import clone_ticket
        return clone_ticket(self, key, summary, include_children, mutation_id)

    def _create_issue_fields(self, fields, *, parent_key=None, mutation_id=None,
                             before_write=None, write_fence=None):
        # Resolve identity before the durable receipt is created. A response-lost create can only
        # be attributed safely when Jira's creator matches this authenticated actor.
        mutation_actor, _existing_receipt = self._mutation_actor_for(
            "issue-create", mutation_id)

        def validate_result(result):
            if not isinstance(result, dict) or not result.get("key"):
                raise UpstreamUnavailable("Jira가 생성 결과 키를 반환하지 않았습니다.")
            return result

        def write():
            # 쓰기는 큐 맨 앞으로 — 뒤에 밀리면 사용자는 '만들어졌나?' 하고 또 누른다.
            with write_upstream():
                if before_write:
                    before_write()
                provider = write_fence.provider_for_write() if write_fence else self.provider
                result = provider.post_json("/rest/api/2/issue", {"fields": fields})
                return validate_result(result)

        def after_success(res):
            key = (res or {}).get("key")
            if parent_key:
                # _invalidate_ticket가 계보를 읽은 뒤 parent의 issue/issueL projection을 비운다.
                # 그 다음 membership을 비워야 생성 전 parent row로 다시 prime되는 왕복이 없다.
                self._invalidate_ticket(parent_key)
                self._invalidate_direct_child_views(parent_key, membership=True)
            else:
                # 독립 Task — 부모가 없다. 대신 이 Task 를 담을 목록/검색 캐시를 넓게 버린다.
                for pfx in ("wbs_build", "vit_bases", "vit_list", "workload", "mytasks", "search"):
                    self.cache.invalidate(f"{pfx}:")
            self.cache.invalidate("epic_cand:")
            self._invalidate_people_views()
            self._record_mutation(MutationEvent(
                "create", key or "", changed_fields=tuple(fields.keys()), parent_key=parent_key))

        res = self._mutation_receipts.execute(
            kind="issue-create", mutation_id=mutation_id,
            payload={"fields": fields, "actor": mutation_actor}, write=write,
            reconcile=lambda receipt: reconcile_created_issue(
                self.provider, (fields.get("project") or {}).get("key") or self.s.project_key, fields,
                getattr(self.s, "epic_link_field_id", ""), receipt, mutation_actor),
            after_success=after_success,
            recover_inflight=validate_result,
            context={"actor": mutation_actor} if mutation_actor else None,
            before_retry=(lambda: self.assert_mutation_actor_identity(mutation_actor))
            if mutation_actor else None,
        )
        return {"key": (res or {}).get("key")}

    def task_types(self):
        """Epic 없이 만들 수 있는 **최상위 티켓 타입** — Sub-Task·Epic 을 뺀 일반 이슈들.
        ('Epic 없음' Task 생성용. 프로젝트 createmeta 기반이라 전사 타입이 새지 않는다.)"""
        return [t["name"] for t in self.project_issue_types()
                if not t.get("subtask") and (t.get("name") or "") != "Epic"]

    def create_epic(self, summary, priority=None, duedate=None, assignee=None,
                    components=None, description=None, epic_name=None, mutation_id=None):
        """최상위 Epic 생성(부모 없음). Epic Name(단축어) 커스텀 필드가 있으면 채운다.
        생성 후 목록/검색 캐시가 낡으므로 관련 캐시를 넓게 버린다."""
        etype = next((t["name"] for t in self.issue_types()
                      if (t.get("name") or "").lower() == "epic"), "Epic")
        fields = {
            "project": {"key": self.s.project_key},
            "issuetype": {"name": etype},
            "summary": summary,
        }
        if description:
            fields["description"] = description
        if priority:
            fields["priority"] = {"name": priority}
        if duedate:
            fields["duedate"] = duedate
        if assignee:
            fields["assignee"] = {"name": assignee}
        if components:
            fields["components"] = [{"name": c} for c in components if c]
        # Epic Name(단축어) — instance마다 custom field id가 다르므로 createmeta에서 검증한다.
        # 잘못된 id를 보내면 field가 존재해도 create screen에 없다는 이유로 Epic 전체 생성이 실패한다.
        enf = self.epic_name_create_field(etype)
        if enf:
            fields[enf] = epic_name or summary
        mutation_actor, _existing_receipt = self._mutation_actor_for(
            "issue-create", mutation_id)

        def validate_result(result):
            if not isinstance(result, dict) or not result.get("key"):
                raise UpstreamUnavailable("Jira가 Epic 생성 결과 키를 반환하지 않았습니다.")
            return result

        def write():
            with write_upstream():
                result = self.provider.post_json("/rest/api/2/issue", {"fields": fields})
                return validate_result(result)

        def after_success(res):
            key = (res or {}).get("key")
            # WBS/현안/에픽 목록이 이 Epic 을 담으려면 관련 목록 캐시를 비운다(넓게).
            for pfx in ("wbs_build", "vit_bases", "vit_list", "epic_options"):
                self.cache.invalidate(f"{pfx}:")
            self._record_mutation(MutationEvent(
                "create_epic", key or "", changed_fields=tuple(fields.keys())))

        res = self._mutation_receipts.execute(
            kind="issue-create", mutation_id=mutation_id,
            payload={"fields": fields, "actor": mutation_actor}, write=write,
            reconcile=lambda receipt: reconcile_created_issue(
                self.provider, self.s.project_key, fields,
                getattr(self.s, "epic_link_field_id", ""), receipt, mutation_actor),
            after_success=after_success,
            recover_inflight=validate_result,
            context={"actor": mutation_actor} if mutation_actor else None,
            before_retry=(lambda: self.assert_mutation_actor_identity(mutation_actor))
            if mutation_actor else None,
        )
        return {"key": (res or {}).get("key")}

    def set_epic_link(self, epic_key, task_keys):
        """기존 Task 들을 Epic 에 넣는다(Epic Link 설정). 각자 PUT — 하나 실패해도 나머지는 진행.
        반환: {ok, linked:[…], failed:[{key,error}]}."""
        enf = self.s.epic_link_field_id
        linked, failed, old_epics = [], [], set()
        for k in task_keys or []:
            k = (k or "").strip()
            if not k:
                continue
            try:
                _old_parent, old_epic = self._lineage_of(k)
                if old_epic:
                    old_epics.add(old_epic)
                self.provider.put_json(f"/rest/api/2/issue/{k}", {"fields": {enf: epic_key}})
                self._invalidate_ticket(k)
                self.cache.invalidate(f"issue:{self.env}:{k}")
                self.cache.invalidate(f"issueL:{self.env}:{k}")
                linked.append(k)
            except Exception as e:
                failed.append({"key": k, "error": str(e)[:200]})
        # 이 Epic 의 자식 목록 캐시 무효화(새로 든 Task 가 보이게)
        for affected_epic in {value for value in old_epics | {epic_key} if value}:
            self._invalidate_direct_child_views(affected_epic, membership=True)
            self.cache.invalidate(f"siblings:{self.env}:epic:{affected_epic}")
        if linked:
            self._record_mutation(MutationEvent(
                "epic_link", epic_key, changed_fields=(enf,), epic_key=epic_key,
                related_keys=tuple(linked)))
        return {"ok": not failed, "linked": linked, "failed": failed}

    def bulk_lookup(self, may_edit=None):
        """Bulk 검증이 쓸 **실값 조회기**(app.domain.bulk.validate_bulk 의 lookup 인자).
        조회는 전부 캐시를 타고, validate_bulk 가 부모/종류별로 한 번씩만 부른다."""
        cli = self

        class _Lookup:
            def badge(self, key):
                try:
                    return cli.ticket_badge(key)
                except Exception:
                    return None

            def child_types(self, key):
                try:
                    return cli.child_types(key)
                except Exception:
                    return None

            def task_types(self):
                try:
                    return cli.task_types()
                except Exception:
                    return None

            def priorities(self):
                try:
                    return [p.get("name") for p in (cli.priorities() or []) if p.get("name")]
                except Exception:
                    return None

            def components(self):
                try:
                    return [c.get("name") for c in (cli.components() or []) if c.get("name")]
                except Exception:
                    return None

            def user_exists(self, uid):
                # 사용자 조회가 막히거나 실패하면 **막지 않는다** — 검증은 도우미지 관문이 아니다.
                try:
                    from app.domain import search as _search
                    hits = _search.search_users(cli, cli.s, uid) or []
                except Exception:
                    return True
                u = (uid or "").strip().lower()
                return any((h.get("id") or "").strip().lower() == u for h in hits)

        lk = _Lookup()
        if may_edit is not None:
            lk.may_edit = may_edit          # 권한 판정은 라우트(세션)가 안다 — 주입받는다
        return lk

    def bulk_create(self, mode, items, desc_to_field=None, mutation_id=None, write_fence=None):
        """검증을 통과한 항목들을 **차례로** 만든다. 하나 실패해도 나머지는 진행(Jira 는 롤백이 없다).
        반환: {ok, created:[{index,key,summary}], failed:[{index,summary,error}]} — set_epic_link 와 같은 형태.

        성능: 항목마다 도는 cascade_suggestion(부모 상태 연쇄 제안)은 **생략**한다 — Bulk 는 대개
        새 부모 밑에 새로 만드는 것이고, 건마다 상류를 두 번 더 치면 100건이 200왕복이 된다."""
        from app.domain.bulk import to_create_kwargs
        from app.auth.base import MutationOutcomeUnknown
        created, failed = [], []
        with self._mutation_batch_scope():
            for i, it in enumerate(items or []):
                summary = (it.get("summary") or "").strip()
                try:
                    if write_fence:
                        write_fence.assert_current()
                    kw = to_create_kwargs(mode, it)
                    if write_fence:
                        kw["write_fence"] = write_fence
                    desc = it.get("description")
                    if desc and desc_to_field:
                        kw["description"] = desc_to_field(desc)
                    if mutation_id:
                        kw["mutation_id"] = "bulk:" + hashlib.sha256(f"{mutation_id}:{mode}:{i}".encode()).hexdigest()
                    r = self.create_child(**kw)
                    created.append({"index": i, "key": (r or {}).get("key"), "summary": summary})
                except Exception as e:
                    failure = {"index": i, "summary": summary, "error": str(e)[:300]}
                    if isinstance(e, MutationOutcomeUnknown):
                        failure.update(code="outcome_unknown", clientMutationId=e.mutation_id,
                                       retryable=True, repeatWrite=False)
                    elif isinstance(e, SessionExpired) and (not isinstance(e, UpstreamError) or e.status == 401):
                        failure.update(code="authentication_required", needLogin=True, service="jira")
                    failed.append(failure)
        return {"ok": not failed, "created": created, "failed": failed}

    def bulk_update(self, items, to_fields):
        """여러 티켓의 필드를 **차례로** 고친다. 하나 실패해도 나머지는 진행(롤백은 없다).

        `to_fields(key, changes) -> dict|None` 은 라우트가 준다 — editmeta 대조·Epic Link
        커스텀 필드 id 처리처럼 **세션과 설정을 아는 판단**은 여기 두지 않는다(단일 수정
        경로와 규칙이 갈라지면 안 된다). None 을 주면 그 항목은 권한 없음으로 실패 처리한다.
        반환 모양은 bulk_create 와 같다 — 화면·에이전트가 같은 코드로 결과를 그린다."""
        updated, failed = [], []
        with self._mutation_batch_scope():
            for i, it in enumerate(items or []):
                key = (it.get("key") or "").strip()
                changes = it.get("changes") or {}
                try:
                    fields = to_fields(key, changes)
                    if not fields:
                        failed.append({"index": i, "summary": key,
                                       "error": "편집 권한이 없거나 바꿀 필드가 없습니다."})
                        continue
                    self.update_fields(key, fields)
                    updated.append({"index": i, "key": key, "fields": sorted(changes)})
                except Exception as e:
                    failed.append({"index": i, "summary": key, "error": str(e)[:300]})
        return {"ok": not failed, "updated": updated, "failed": failed}

    def bulk_comment(self, items, to_body=None):
        """여러 티켓에 코멘트를 **차례로** 남긴다. `to_body(html)` 로 저장 형식을 맞춘다."""
        created, failed = [], []
        with self._mutation_batch_scope():
            for i, it in enumerate(items or []):
                key = (it.get("key") or "").strip()
                body = it.get("body") or ""
                try:
                    self.add_comment(key, to_body(body) if to_body else body)
                    created.append({"index": i, "key": key})
                except Exception as e:
                    failed.append({"index": i, "summary": key, "error": str(e)[:300]})
        return {"ok": not failed, "created": created, "failed": failed}

    def my_task_context(self):
        """현재 사용자의 Task 맥락 — 검색어가 **없을 때** '내 것' 을 위로 올리기 위한 집합.
        반환 {me, modules[], taskKeys[], epicKeys[]} (JSON 캐시라 list). 짧게 캐시한다.
          · modules  = people.yaml 에서 내가 속한 모듈(내가 없으면 빈 목록)
          · taskKeys = 내가 담당/보고한 티켓 키   · epicKeys = 그 티켓들의 소속 Epic 키
        """
        me = ((self.current_user() or {}).get("id") or "").strip()
        ck = f"myctx:{self.env}:{me or '-'}"

        def do():
            from app.infra.settings import load_people
            mods = [m for m, ids in (load_people() or {}).items()
                    if me and me in (ids or [])]
            tks, eks = [], []
            if me:
                pk = self.s.project_key
                enf = self.s.epic_link_field_id
                safe = me.replace('"', " ")
                jql = f'project = {pk} AND (assignee = "{safe}" OR reporter = "{safe}")'
                try:
                    for it in (self._search(jql, cache_key=ck + ":s", max_results=200) or []):
                        k = it.get("key")
                        if k:
                            tks.append(k)
                        ek = (it.get("fields") or {}).get(enf)
                        if ek and ek not in eks:
                            eks.append(ek)
                except Exception:
                    pass
            return {"me": me, "modules": mods, "taskKeys": tks, "epicKeys": eks}
        try:
            return self.cache.get_or_set(ck, self.OPTIONS_TTL, do)[0]
        except Exception:
            return {"me": me, "modules": [], "taskKeys": [], "epicKeys": []}

    def parent_task_candidates(self, q="", limit=20, exclude_linked=False):
        """**Epic 에 넣을 수 있는 Task** 후보(= Sub-Task 의 상위 Task 피커).

        예전 이름은 `epic_candidates` 였는데 **주는 것은 Epic 이 아니라 Task** 라 오해를 낳았다
        — 에이전트가 이 결과를 티켓의 Epic Link 로 쓰다가 매번 빈 값이 됐다(실측).
        진짜 Epic 목록은 `epic_options()` 다.

        조립 결과를 통째로 캐시 — **조립 결과를 통째로 캐시**(긴 TTL). 첫 로딩이 느렸던 이유는
        200건 검색·200건 write-through·소속 Epic 이름 해석·정렬을 매 호출마다 다시 했기 때문.
        q 별로 결과를 캐시하면 재조회는 cache.get 한 번이다(새 Task/Epic Link 변경 시 'epic_cand:' 무효화)."""
        ql = (q or "").strip().lower()
        ck = f"epic_cand:res:{self.env}:{ql}:{int(limit)}:{int(bool(exclude_linked))}"
        for attempt in range(2):
            try:
                return self.cache.get_or_set(
                    ck, self.OPTIONS_TTL,
                    lambda: self._parent_task_candidates_build(q, limit, exclude_linked))[0]
            except QueryStateChanged:
                if attempt:
                    raise
                # Only this safe read retries once. Authentication/permission/network errors
                # retain their existing handling, and no write is repeated.

    def _parent_task_candidates_build(self, q="", limit=20, exclude_linked=False):
        """Epic 에 넣을 **기존 Task 후보** — 일반 이슈(Epic·Sub-Task 제외). q 로 키/제목 필터.
        exclude_linked=True 면 **이미 다른 Epic 에 속한 Task 를 뺀다**(자르기 전에 걸러야 소속 없는
        후보가 limit 안에 남는다). JQL 은 단순히(project + 최신순), 나머지는 파이썬에서 — mock/prod 공통."""
        pk = self.s.project_key
        # 필터·관련도 정렬에 앞서 최신 200건만 모은다. 전체 프로젝트 snapshot을 만들지 않고
        # q와 무관한 bounded prefix를 공유하며, 새 Task/필드 변경은 기존 정책으로 무효화한다.
        raws = search_prefix(self, f"project = {pk} ORDER BY updated DESC")["issues"]
        enf = self.s.epic_link_field_id
        ql = (q or "").strip().lower()
        out = []
        for it in raws:
            f = it.get("fields") or {}
            itype = f.get("issuetype") or {}
            tname = itype.get("name") or ""
            if tname == "Epic" or itype.get("subtask"):
                continue
            if exclude_linked and f.get(enf):        # 이미 Epic 에 속함 → 제외(자르기 전에)
                continue
            key = it.get("key") or ""
            summ = f.get("summary") or key
            if ql and ql not in key.lower() and ql not in summ.lower():
                continue
            # 담당자 — 검색 필드에 이미 있어 **추가 부하 없이** 그대로 싣는다(상위 Task 고를 때 참고).
            asg = f.get("assignee") or {}
            comp = ((f.get("components") or [{}])[0] or {}).get("name")     # 모듈 판정(첫 컴포넌트)
            out.append({
                "key": key, "summary": summ, "type": tname,
                "statusCategory": _norm_cat(((f.get("status") or {}).get("statusCategory") or {}).get("key")),
                "epicKey": f.get(enf) or None,
                "assignee": real_name(asg.get("displayName") or asg.get("name")) or None,
                "assigneeId": asg.get("name") or None,
                "_comp": comp, "_asgId": asg.get("name") or "",
            })
            # 검색 중이면 관련도(updated) 순서대로 limit 에서 끊는다 — 이름으로 좁혔는데 내 것이
            # 앞으로 튀면 오히려 헷갈린다. 검색어가 없을 땐 **끊지 않고 다 모아** 아래서 정렬한다
            # (limit 에서 미리 끊으면 뒤쪽의 내 Task 가 정렬 대상에 들지도 못한다).
            if ql and len(out) >= max(1, min(limit, 100)):
                break
        cap = max(1, min(limit, 100))
        # 검색어가 없으면 '내 것' 을 위로: 0) 내가 담당/보고한 Task  1) 내 모듈 Task  2) 그 외.
        if not ql:
            ctx = self.my_task_context()
            mine = set(ctx.get("taskKeys") or []); me = ctx.get("me") or ""
            mods = set(ctx.get("modules") or [])
            def rank(i):
                if i["key"] in mine or (me and i["_asgId"] == me):
                    return 0
                if i["_comp"] and i["_comp"] in mods:
                    return 1
                return 2
            out.sort(key=rank)                                    # stable — 같은 등급은 updated 순 유지
        out = out[:cap]                                           # 정렬 뒤 잘라 내 Task 가 살아남게
        for i in out:
            i.pop("_comp", None); i.pop("_asgId", None)
        # 소속 Epic 이름 — 검색 결과엔 Epic 키만 있다. **구별되는 Epic 만** ticket_badge(캐시·경량)로
        # 이름을 채운다(내 Task 화면이 쓰는 것과 같은 방식). 후보들이 Epic 을 공유해 조회 수는 적다.
        names = self.epic_metadata_title_map(
            {i["epicKey"] for i in out if i["epicKey"]}, best_effort=True)
        for i in out:
            i["epicName"] = names.get(i["epicKey"]) if i["epicKey"] else None
        return {"items": out}

    def components(self, *, strict=False):
        def do():
            path = f"/rest/api/2/project/{self.s.project_key}/components"
            return [{"id": str(x.get("id")), "name": x.get("name") or ""}
                    for x in (self.provider.get_json(path) or [])]
        try:
            return self.cache.get_or_set(f"components:{self.env}", self.OPTIONS_TTL, do)[0]
        except Exception:
            if strict:
                raise
            return []

    def epic_options(self, q=""):
        """소속 Epic 편집 드롭다운 후보 — **조립 결과를 q 별로 캐시**(긴 TTL). 재조회 즉시.
        (create_epic·Epic 편집이 'epic_options:' 프리픽스로 무효화.)"""
        ql = (q or "").strip().lower()
        ck = f"epic_options:res:{self.env}:{ql}"
        return self.cache.get_or_set(ck, self.OPTIONS_TTL, lambda: self._epic_options_build(q))[0]

    def _epic_options_build(self, q=""):
        """Epic 후보 — **요약·Epic Name·키** 무엇으로 쳐도 찾는다(대소문자 무시). 편집 드롭다운용.

        Epic 목록 전체(수십 개)를 한 번 받아 **파이썬에서** 거른다. JQL 의 `"Epic Name" ~` 절은
        구버전/mock 에서 파싱이 안 될 수 있어, 매칭을 서버에 맡기면 Epic Name 으로만 맞는 항목이
        통째로 빠진다(요약만 검색됨). 목록은 캐시하므로 매 타건마다 prod 를 왕복하지 않는다.
        """
        q = (q or "").strip().lower()
        jql = f'project = {self.s.project_key} AND issuetype = Epic ORDER BY key'
        # Failed searches must propagate; otherwise the outer cache stores an empty success.
        raws = self._search(jql, cache_key=f"epic_options:all:{self.env}",
                            max_results=200, ttl=self.EPIC_LIST_TTL) or []
        nf = self.s.epic_name_field_id
        out = []
        for r in raws:
            f = r.get("fields") or {}
            key = r.get("key") or ""
            summ = f.get("summary") or ""
            # name = 단축어(Epic Name), summary = 요약. **둘 다 준다** — 목록에서 단축어만 보이면
            # 비슷한 이름끼리 구별이 안 되고, 요약만 보이면 평소 부르는 이름이 안 보인다.
            name = (f.get(nf) if nf else None) or summ or key
            if q and q not in key.lower() and q not in summ.lower() and q not in (name or "").lower():
                continue
            out.append({"key": key, "name": name, "summary": summ})
        # 검색어가 없으면 **내 Task 에 유관한 Epic** 을 위로 올린다(그 다음 기존 key 순).
        if not q:
            eks = set(self.my_task_context().get("epicKeys") or [])
            out.sort(key=lambda e: 0 if e["key"] in eks else 1)   # stable — 나머지는 key 순 유지
        return out[:20]

    def label_suggestions(self, q=""):
        """라벨 자동완성. Jira DC 는 JQL 자동완성 엔드포인트로 준다.
        없으면(구버전·권한) 빈 목록 — 그때는 사용자가 새로 적어 넣으면 된다.
        라벨은 거의 안 바뀐다 → **질의별로 캐시**(빈 질의 기본목록이 특히 자주·느리다). refresh 로 비워짐."""
        ql = (q or "").strip()

        def do():
            try:
                data = self.provider.get_json(
                    "/rest/api/2/jql/autocompletedata/suggestions",
                    params={"fieldName": "labels", "fieldValue": ql}) or {}
                return [x.get("value") or "" for x in (data.get("results") or []) if x.get("value")]
            except Exception:
                return []
        return self.cache.get_or_set(f"labels:{self.env}:{ql.lower()}", self.OPTIONS_TTL, do)[0]

    # ── 상태 전이 ──────────────────────────────────────────────────────
    # Jira 는 "상태를 지정" 하는 게 아니라 **워크플로가 허용한 전이 id** 를 실행한다. 그래서
    # 가능한 목록은 티켓의 현재 상태에 따라 매번 달라진다 → 캐시하지 않는다(낡은 목록은
    # 곧 400 이다). ?expand=transitions.fields 로 **전이 화면에 무엇을 물어야 하는지**까지
    # 받아 온다 — 이게 없으면 클라이언트는 필수 입력을 알 수 없다.
    DONE_PREFERRED = "resolved"        # 완료로 보낼 때 기본 목적지(§ 아래 주석)

    TIMECFG_TTL = 6 * 3600     # 인스턴스 설정이라 자주 안 바뀐다

    def timetracking(self):
        """이 인스턴스에서 **하루가 몇 시간인가**. '1d' 는 여기서 8h 가 될 수도 24h 가 될 수도
        있다(Jira 관리자 설정). 추측하면 사용자가 적은 '1d' 와 Jira 가 기록한 값이 달라진다 —
        읽어 와서 화면에 그대로 알린다. 못 읽으면 Jira DC 기본값(8h/일, 5일/주)."""
        def do():
            cfg = self.provider.get_json("/rest/api/2/configuration") or {}
            tt = cfg.get("timeTrackingConfiguration") or {}
            return {"hoursPerDay": float(tt.get("workingHoursPerDay") or 8),
                    "daysPerWeek": float(tt.get("workingDaysPerWeek") or 5),
                    "enabled": bool(cfg.get("timeTrackingEnabled", True))}
        try:
            return self.cache.get_or_set(f"timecfg:{self.env}", self.TIMECFG_TTL, do)[0]
        except Exception:
            return {"hoursPerDay": 8.0, "daysPerWeek": 5.0, "enabled": True}

    def transitions(self, key, *, strict=False):
        """이 티켓의 전이·화면·LTM 댓글 조건. strict 호출은 실패를 빈 선택지로 숨기지 않는다."""
        try:
            data = self.provider.get_json(f"/rest/api/2/issue/{key}/transitions",
                                          params={"expand": "transitions.fields"})
        except SessionExpired:
            raise
        except Exception:
            if strict:
                raise
            return []
        rows = data.get("transitions") if isinstance(data, dict) else None
        if strict and not isinstance(rows, list):
            raise UpstreamUnavailable("Jira 전환 정보를 확인할 수 없습니다.")
        out = []
        for t in rows or []:
            to = t.get("to") or {}
            cat = norm_cat((to.get("statusCategory") or {}).get("key"))
            screen = self._screen_fields(t.get("fields") or {})
            out.append({
                "id": str(t.get("id")), "name": t.get("name") or "",
                "to": to.get("name") or "", "toId": str(to.get("id") or ""),
                "toCategory": cat,
                "hasScreen": bool(t.get("hasScreen")),
                "fields": screen,
                "commentRequired": any(
                    (field.get("system") or field.get("id")) == "comment" and field.get("required")
                    for field in screen["fields"]),
            })
        # 완료로 가는 길이 여럿이면(Resolved/Closed) **Resolved 를 먼저** 놓는다.
        # 우리 앱에서 '완료' 는 "작업자가 끝냈다" 이지 "검증까지 끝나 닫혔다" 가 아니다 —
        # Closed 는 확인 절차를 거친 쪽이므로 앱이 임의로 보낼 자리가 아니다.
        out.sort(key=lambda t: (t["toCategory"] != "done",
                                (t["to"] or "").lower() != self.DONE_PREFERRED))
        return out

    # 우리가 폼으로 그릴 수 있는 필드 타입만 통과시킨다. 모르는 필수 필드가 하나라도 있으면
    # 그 전이는 앱에서 처리하지 않고 Jira 로 넘긴다 — 사용자가 폼을 다 채운 뒤 400 을 맞는
    # 것보다, 처음부터 안 열어 주고 이유를 말하는 편이 낫다.
    RENDERABLE = {"worklog", "user", "resolution", "comment", "string", "number", "date",
                  "datetime", "option", "priority"}

    def _screen_fields(self, raw):
        out, unsupported = [], []
        for fid, f in (raw or {}).items():
            sch = f.get("schema") or {}
            # ★ 타입은 schema.type 으로 읽는다. system 을 먼저 보면 'assignee' 같은 **필드 이름**이
            #   타입 자리에 와서 렌더 가능한데도 미지원으로 떨어진다(실제로 그랬다).
            #   system 은 "이 필드가 무엇인가"(assignee/resolution/…)이고 type 은 "어떻게 입력하나"다.
            typ = (sch.get("type") or "").lower()
            if typ == "array":
                typ = (sch.get("items") or "").lower()
            system = (sch.get("system") or "").lower()
            item = {"id": fid, "name": f.get("name") or fid, "type": typ, "system": system,
                    "required": bool(f.get("required")),
                    "allowedValues": [{"id": str(v.get("id")), "name": v.get("name") or v.get("value") or ""}
                                      for v in (f.get("allowedValues") or [])]}
            if typ in self.RENDERABLE:
                out.append(item)
            elif item["required"]:
                unsupported.append(item["name"])
        if unsupported:
            return {"fields": out, "unsupported": unsupported}
        return {"fields": out, "unsupported": []}

    def _authoritative_transition(self, key, transition_id):
        """Read one transition directly from Jira and freeze its security-relevant metadata.

        ``targetStatus*`` values sent by the browser are presentation hints from an earlier GET;
        they are never authority for completion/comment policy.  In particular, a stale or forged
        client must not turn an ordinary transition into a Done transition (or the inverse) by
        changing ``targetStatusCategory``.
        """
        tid = str(transition_id or "").strip()
        if not tid:
            raise ValueError("전환 ID가 없습니다.")
        data = self.provider.get_json(
            f"/rest/api/2/issue/{key}/transitions",
            params={"expand": "transitions.fields"},
        ) or {}
        rows = data.get("transitions") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise UpstreamUnavailable("Jira 전환 정보를 확인할 수 없습니다.")
        raw = next((row for row in rows if isinstance(row, dict)
                    and str(row.get("id") or "").strip() == tid), None)
        if raw is None:
            raise ValueError("현재 상태에서는 이 전환을 실행할 수 없습니다. 화면을 다시 열어 주세요.")
        target = raw.get("to") if isinstance(raw.get("to"), dict) else {}
        target_id = str(target.get("id") or "").strip()
        target_name = str(target.get("name") or "").strip()
        if not target_id and not target_name:
            raise UpstreamUnavailable("Jira 전환 목적 상태를 확인할 수 없습니다.")

        screen = self._screen_fields(raw.get("fields") or {})
        if screen.get("unsupported"):
            raise ValueError(
                "앱에서 처리할 수 없는 필수 항목이 있습니다: "
                + ", ".join(screen["unsupported"]))
        allowed, required, resolution_values = set(), set(), []
        supported_semantics = {"worklog", "assignee", "resolution", "comment"}
        unsupported_required = []
        for field in screen.get("fields") or []:
            field_id = str(field.get("id") or "").strip().lower()
            system = str(field.get("system") or "").strip().lower()
            semantic = system or field_id
            allowed.update(value for value in (field_id, system) if value)
            if field.get("required"):
                required.add(semantic)
                if semantic not in supported_semantics:
                    unsupported_required.append(field.get("name") or semantic)
            if semantic == "resolution":
                resolution_values = sorted({
                    str(value.get("name") or "").strip()
                    for value in (field.get("allowedValues") or [])
                    if str(value.get("name") or "").strip()
                }, key=str.casefold)
        if unsupported_required:
            raise ValueError(
                "앱에서 입력할 수 없는 필수 전환 항목이 있습니다: "
                + ", ".join(unsupported_required))
        return {
            "transitionId": tid,
            "targetStatusId": target_id,
            "targetStatusName": target_name,
            "targetStatusCategory": norm_cat(
                ((target.get("statusCategory") or {}).get("key"))),
            "allowedFields": sorted(allowed),
            "requiredFields": sorted(required),
            "resolutionValues": resolution_values,
        }

    @staticmethod
    def _validate_transition_hint(authority, *, target_status_id=None,
                                  target_status_name=None, target_status_category=None):
        """Reject a stale UI target when it supplied one; missing legacy hints remain valid."""
        comparisons = (
            (target_status_id, authority.get("targetStatusId"), "상태 ID"),
            (target_status_name, authority.get("targetStatusName"), "상태 이름"),
        )
        for supplied, actual, label in comparisons:
            if (str(supplied or "").strip()
                    and str(supplied).strip().casefold() != str(actual or "").strip().casefold()):
                raise ValueError(f"전환 목적 {label}가 변경되었습니다. 화면을 다시 열어 주세요.")
        supplied_category = str(target_status_category or "").strip().lower()
        if supplied_category:
            if supplied_category in {"new", "indeterminate", "undefined"}:
                supplied_category = norm_cat(supplied_category)
            if supplied_category != authority.get("targetStatusCategory"):
                raise ValueError("전환 목적 상태 분류가 변경되었습니다. 화면을 다시 열어 주세요.")

    @staticmethod
    def _validate_transition_inputs(authority, *, time_spent=None, assignee=None,
                                    resolution=None, comment=None):
        allowed = set(authority.get("allowedFields") or ())
        required = set(authority.get("requiredFields") or ())
        done = authority.get("targetStatusCategory") == "done"
        supplied = {
            "worklog": bool(str(time_spent or "").strip()),
            "assignee": bool(str(assignee or "").strip()),
            "resolution": bool(str(resolution or "").strip()),
            "comment": bool(str(comment or "").strip()),
        }
        for semantic in ("worklog", "assignee", "resolution"):
            if supplied[semantic] and semantic not in allowed:
                raise ValueError(f"현재 전환 화면에는 {semantic} 항목이 없습니다. 다시 열어 주세요.")
        # Jira DC accepts optional Done comments even when its screen omits comment metadata.
        if supplied["comment"] and "comment" not in allowed and not done:
            raise ValueError("현재 전환 화면에는 코멘트 항목이 없습니다. 다시 열어 주세요.")
        for semantic in required:
            if semantic in supplied and not supplied[semantic]:
                raise ValueError(f"필수 전환 항목을 입력해 주세요: {semantic}")
        choices = authority.get("resolutionValues") or []
        if supplied["resolution"] and choices and not any(
                str(resolution).strip().casefold() == str(choice).strip().casefold()
                for choice in choices):
            raise ValueError("선택한 처리 방법이 현재 전환에서 허용되지 않습니다.")

    @ordered_ticket_mutation
    def do_transition(self, key, transition_id, *, time_spent=None, assignee=None,
                      resolution=None, comment=None, target_status_id=None,
                      target_status_name=None, target_status_category=None,
                      mutation_id=None, _legacy_empty_comment=None):
        """전이 실행. 화면 필드는 Jira 규약대로 fields/update 에 나눠 싣는다
        (worklog·comment 는 '추가' 라 update, resolution·assignee 는 '설정' 이라 fields).

        ★ **그 전이의 화면에 있는 필드만 보낸다.** Jira 는 화면에 없는 필드를 넣으면 400 을
          낸다("Field 'resolution' cannot be set, it is not on the appropriate screen").
          Open→In Progress 처럼 화면이 없는 전이에는 아무것도 안 보내야 한다. 무엇이 화면에
          있는지는 transitions() 응답이 이미 알고 있으니 그걸로 거른다.
        """
        tid = str(transition_id)
        comment = comment if str(comment or "").strip() else None
        mutation_actor, existing_receipt = self._mutation_actor_for(
            "transition", mutation_id)
        if existing_receipt:
            stored_context = existing_receipt.get("context")
            authority = (stored_context or {}).get("authority") \
                if isinstance(stored_context, dict) else None
            if not isinstance(authority, dict) or authority.get("transitionId") != tid:
                # Pre-context receipts cannot safely reconstruct the authoritative target after a
                # response-lost transition has removed itself from the available list.
                raise ValueError(
                    "이전 전환 복구 정보가 부족합니다. Jira에서 현재 상태를 확인해 주세요.")
        else:
            authority = self._authoritative_transition(key, tid)
        self._validate_transition_hint(
            authority, target_status_id=target_status_id,
            target_status_name=target_status_name,
            target_status_category=target_status_category)
        logical_payload = {
            "key": str(key or "").upper(), "transitionId": tid,
            "timeSpent": time_spent or "", "assignee": assignee or "",
            "resolution": resolution or "", "comment": comment or "",
            # Security and recovery identity comes only from the fresh Jira transition metadata
            # (or its durable receipt on response-loss retry), never from browser hints.
            "targetStatusId": authority.get("targetStatusId") or "",
            "targetStatusName": authority.get("targetStatusName") or "",
            "targetStatusCategory": authority.get("targetStatusCategory") or "",
            "allowedFields": authority.get("allowedFields") or [],
            "requiredFields": authority.get("requiredFields") or [],
            "actor": mutation_actor,
        }
        if existing_receipt and not comment and _legacy_empty_comment:
            legacy_payload = {**logical_payload, "comment": _legacy_empty_comment}
            if existing_receipt.get("fingerprint") == self._mutation_receipts.fingerprint(legacy_payload):
                comment, logical_payload = _legacy_empty_comment, legacy_payload
        self._validate_transition_inputs(
            authority, time_spent=time_spent, assignee=assignee,
            resolution=resolution, comment=comment)

        def validate_result(result):
            return result if isinstance(result, dict) and result else {"ok": True}

        def write():
            # Re-read immediately before every POST and require the screen to match the frozen
            # authority. Pending retries reconcile *before* arriving here, so a proven commit does
            # not pay this fetch, while a proven-absent retry cannot use a stale workflow screen.
            try:
                fresh = self._authoritative_transition(key, tid)
            except (UpstreamUnavailable, UpstreamError) as exc:
                if isinstance(exc, UpstreamError) and exc.status < 500:
                    raise
                # Only this read is covered: no POST has started, so a retry needs no reconciliation.
                error_type = MutationPreflightBusy if isinstance(exc, UpstreamBusy) else MutationPreflightUnavailable
                raise error_type("전환 실행 전 Jira 정보를 확인하지 못했습니다. 같은 요청으로 다시 시도해 주세요.") from exc
            if fresh != authority:
                raise ValueError("전환 화면 정보가 바뀌었습니다. 화면을 다시 열어 주세요.")
            allowed = set(authority.get("allowedFields") or ())
            body = {"transition": {"id": tid}}
            fields, update = {}, {}
            if resolution and "resolution" in allowed:
                fields["resolution"] = {"name": resolution}
            if assignee and "assignee" in allowed:
                fields["assignee"] = {"name": assignee}
            if time_spent and "worklog" in allowed:
                update["worklog"] = [{"add": {"timeSpent": time_spent}}]
            # 코멘트는 화면에 없어도 대개 받아 준다(transition comment 는 특별 취급). 일반 전이는
            # 화면 선언을 따르되, 완료 전이에 작성한 선택 댓글은 prod 메타데이터가
            # comment를 누락하더라도 함께 보낸다. 빈 댓글은 update에 넣지 않는다.
            if comment and ("comment" in allowed
                            or authority.get("targetStatusCategory") == "done"):
                update["comment"] = [{"add": {"body": comment}}]
            if fields:
                body["fields"] = fields
            if update:
                body["update"] = update
            result = self.provider.post_json(
                f"/rest/api/2/issue/{key}/transitions", body)
            # Jira's transition API commonly answers 204 No Content. Normalize that confirmed
            # success so a durable receipt can replay a stable JSON value.
            return validate_result(result)

        def after_success(_result):
            # 상태·담당·해결이 한꺼번에 바뀐다 → 본문/댓글을 즉시 다시 채운다(쓰기 우선순위).
            self._invalidate_ticket(key, comments=bool(comment))
            self._invalidate_people_views()   # 상태·담당 변경 → 워크로드/활동 집계도 낡는다
            changed = ["status", "resolution", "assignee", "timespent"]
            if comment:
                changed.append("comment")
            self._record_mutation(MutationEvent(
                "transition", key, changed_fields=tuple(changed)))

        return self._mutation_receipts.execute(
            kind="transition", mutation_id=mutation_id, payload=logical_payload,
            write=write,
            reconcile=lambda receipt: reconcile_transition(
                self.provider, key, tid,
                authority.get("targetStatusId"), authority.get("targetStatusName"),
                receipt, comment or "", mutation_actor),
            after_success=after_success,
            context={"authority": authority, "actor": mutation_actor}
            if mutation_actor else None,
            recover_inflight=validate_result,
            before_retry=(lambda: self.assert_mutation_actor_identity(mutation_actor))
            if mutation_actor else None,
        )

    def cascade_suggestion(self, child_key, *, created=False):
        """전이/생성 **후처리** — 하위 티켓 변화가 부모 상태 규칙을 촉발하면 '부모도 바꿀까?' 제안을 만든다.
        **Jira 를 자동으로 바꾸지 않는다** — 프론트가 이 제안으로 확인 팝업을 띄우고, 사용자가 [예] 하면
        기존 전이 경로(TransitionDialog/do_transition)로 부모를 전이한다. 제안 없으면 None.

        부모 = 하위의 직접 parent(Sub-Task→상위 Task). 규칙(변화 후 **현재 상태** 기준):
          R1 완료   : 하위가 done & 부모 not done & **모든 하위가 done** → 부모를 완료(Resolved 우선)로?
          R2 진행중 : 하위가 inprogress & 부모가 todo(Open)             → 부모를 진행중으로?
          R3 재열림 : (하위가 not done | 새 하위 생성) & 부모가 done     → 부모를 Reopened 로?
        갈 수 있는 전이가 부모에 없으면(워크플로 제약) 제안하지 않는다(할 수 있는 게 없으니).
        캐시 지연을 피하려 부모/하위 상태는 Jira 에서 **직접(fresh)** 읽는다 — 후처리 1회라 비용 무시 가능."""
        prov = self.provider
        try:
            cf = (prov.get_json(f"/rest/api/2/issue/{child_key}",
                                params={"fields": "status,parent"}).get("fields") or {})
            parent_key = (cf.get("parent") or {}).get("key")
            if not parent_key:
                return None
            ccat = norm_cat((((cf.get("status") or {}).get("statusCategory")) or {}).get("key"))
            pf = (prov.get_json(f"/rest/api/2/issue/{parent_key}",
                                params={"fields": "summary,status,subtasks,issuetype,assignee"}).get("fields") or {})
        except SessionExpired:
            raise
        except Exception:
            return None
        pcat = norm_cat((((pf.get("status") or {}).get("statusCategory")) or {}).get("key"))

        def _scat(s):
            return norm_cat(((((s.get("fields") or {}).get("status")) or {}).get("statusCategory") or {}).get("key"))

        rule, target_cat, want_reopen = None, None, False
        if created:
            if pcat == "done":
                rule, want_reopen = "reopen", True
        elif ccat == "done" and pcat != "done":
            cats = [_scat(s) for s in (pf.get("subtasks") or [])]
            if cats and all(c == "done" for c in cats):
                rule, target_cat = "done", "done"
        elif ccat == "inprogress" and pcat == "todo":
            rule, target_cat = "inprogress", "inprogress"
        elif ccat != "done" and pcat == "done":
            rule, want_reopen = "reopen", True
        if not rule:
            return None

        try:
            trs = self.transitions(parent_key) or []
        except Exception:
            return None
        if want_reopen:
            pick = (next((t for t in trs if (t.get("to") or "").lower() == "reopened"), None)
                    or next((t for t in trs if t.get("toCategory") == "todo"), None))
        else:
            pick = next((t for t in trs if t.get("toCategory") == target_cat), None)
        if not pick:
            return None
        fld = pick.get("fields") or {}
        pa = pf.get("assignee") or {}
        return {
            "rule": rule,
            "parentKey": parent_key,
            "parentSummary": pf.get("summary") or "",
            "parentStatus": ((pf.get("status") or {}).get("name")) or "",
            "parentType": ((pf.get("issuetype") or {}).get("name")) or "",
            "parentAssignee": real_name(pa.get("displayName") or pa.get("name")) if pa else None,
            "transition": {
                "id": pick["id"], "name": pick.get("name") or "",
                "to": pick.get("to") or "", "toId": pick.get("toId") or "",
                "toCategory": pick.get("toCategory") or "",
                "needsScreen": bool(fld.get("fields")) or bool(fld.get("unsupported")),
                "fields": pick.get("fields"),
            },
        }

    def add_comment(self, key, body, mutation_id=None):
        """코멘트 작성 (body = Jira wiki markup). 반환: 생성된 코멘트 객체."""
        mutation_actor, _existing_receipt = self._mutation_actor_for(
            "comment-create", mutation_id)

        def after_success(_result):
            self._invalidate_ticket(key, comments=True)
            self._record_mutation(MutationEvent("comment", key, changed_fields=("comment",)))

        def validate_result(result):
            if not isinstance(result, dict) or not result.get("id"):
                raise UpstreamUnavailable("Jira가 생성된 댓글 ID를 반환하지 않았습니다.")
            return result

        def write():
            result = self.provider.post_json(
                f"/rest/api/2/issue/{key}/comment", {"body": body})
            return validate_result(result)

        return self._mutation_receipts.execute(
            kind="comment-create", mutation_id=mutation_id,
            payload={"key": str(key).upper(), "body": body, "actor": mutation_actor},
            write=write,
            reconcile=lambda receipt: reconcile_comment(
                self.provider, key, body, receipt, mutation_actor),
            after_success=after_success,
            recover_inflight=validate_result,
            context={"actor": mutation_actor} if mutation_actor else None,
            before_retry=(lambda: self.assert_mutation_actor_identity(mutation_actor))
            if mutation_actor else None,
        )

    def update_comment(self, key, comment_id, body):
        """코멘트 수정 (본인 것). body = Jira wiki markup."""
        res = self.provider.put_json(
            f"/rest/api/2/issue/{key}/comment/{comment_id}", {"body": body})
        self._invalidate_ticket(key, comments=True)
        self._record_mutation(MutationEvent("comment", key, changed_fields=("comment",)))
        return res

    def delete_comment(self, key, comment_id):
        """코멘트 삭제 (본인 것)."""
        self.provider.delete(f"/rest/api/2/issue/{key}/comment/{comment_id}")
        self._invalidate_ticket(key, comments=True)
        self._record_mutation(MutationEvent("comment", key, changed_fields=("comment",)))
        return {"ok": True}

    def upload_attachment(self, key, filename, data, content_type=None, mutation_id=None):
        """첨부 단일 파일 업로드. 반환: 첨부 객체 리스트(확정 파일명·id — !파일명! 참조에 사용).
        이미지 붙여넣기 제출 시 파일당 한 번씩 호출한다."""
        mutation_actor, _existing_receipt = self._mutation_actor_for(
            "attachment-create", mutation_id)

        def validate_result(result):
            rows = result if isinstance(result, list) else ([result] if isinstance(result, dict) else [])
            if not rows or not (rows[0] or {}).get("id"):
                raise UpstreamUnavailable("Jira가 생성된 첨부 ID를 반환하지 않았습니다.")
            return rows

        def write():
            result = self.provider.post_multipart(
                f"/rest/api/2/issue/{key}/attachments", filename, data, content_type)
            return validate_result(result)

        def after_success(_result):
            self._invalidate_ticket(key, attachments=True)
            self._record_mutation(MutationEvent(
                "attachment", key, changed_fields=("attachment",)))

        return self._mutation_receipts.execute(
            kind="attachment-create", mutation_id=mutation_id,
            payload={
                "key": str(key).upper(), "filename": str(filename or ""),
                "size": len(data or b""), "sha256": hashlib.sha256(data or b"").hexdigest(),
                "actor": mutation_actor,
            },
            write=write,
            reconcile=lambda receipt: reconcile_attachment(
                self.provider, key, filename, len(data or b""), receipt, mutation_actor),
            after_success=after_success,
            recover_inflight=validate_result,
            context={"actor": mutation_actor} if mutation_actor else None,
            before_retry=(lambda: self.assert_mutation_actor_identity(mutation_actor))
            if mutation_actor else None,
        )

    def delete_attachment(self, attachment_id, key=None):
        """첨부 삭제 (제출 취소·부분실패 롤백용). key 주면 그 티켓 첨부 캐시도 무효화."""
        self.provider.delete(f"/rest/api/2/attachment/{attachment_id}")
        if key:
            self._invalidate_ticket(key, attachments=True)
        self._record_mutation(MutationEvent(
            "attachment", key or "", changed_fields=("attachment",)))
        return {"ok": True}

    LINK_TYPES_TTL = 24 * 3600            # 링크 타입은 인스턴스 설정 — 거의 안 바뀐다

    def link_types(self, *, strict=False):
        """이슈 링크 타입 — [{name, inward, outward}]. 링크 걸 때 관계 선택지로 쓴다.
        하드코딩 금지(인스턴스마다 다르다). 조회 실패 시 Jira 기본 4종으로 폴백."""
        def do():
            data = self.provider.get_json("/rest/api/2/issueLinkType")
            out = []
            for t in ((data or {}).get("issueLinkTypes") or []):
                if t.get("name"):
                    out.append({"name": t["name"], "inward": t.get("inward") or t["name"],
                                "outward": t.get("outward") or t["name"]})
            return out
        try:
            got = self.cache.get_or_set(f"linktypes:{self.env}", self.LINK_TYPES_TTL, do)[0]
        except Exception:
            if strict:
                raise
            got = []
        if strict:
            return got
        return got or [
            {"name": "Relates", "inward": "relates to", "outward": "relates to"},
            {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
            {"name": "Duplicate", "inward": "is duplicated by", "outward": "duplicates"},
            {"name": "Cloners", "inward": "is cloned by", "outward": "clones"},
        ]

    def add_issue_link(self, key, other_key, type_name, direction="outward"):
        """이슈 링크 생성. direction=outward 면 `key --(type.outward)--> other_key`.
        (예: Blocks/outward = 이 티켓이 상대를 막는다. inward 면 반대.)"""
        if not other_key or other_key.upper() == (key or "").upper():
            raise ValueError("자기 자신에는 링크할 수 없습니다.")
        inward, outward = (key, other_key) if direction == "outward" else (other_key, key)
        self.provider.post_json("/rest/api/2/issueLink", {
            "type": {"name": type_name or "Relates"},
            "inwardIssue": {"key": inward}, "outwardIssue": {"key": outward}})
        # 양쪽 다 무효화 — 상대 티켓에서도 곧바로 보여야 한다
        self._invalidate_ticket(key, links=True)
        self._invalidate_ticket(other_key, links=True)
        self._record_mutation(MutationEvent(
            "link", key, changed_fields=("issuelinks",), related_keys=(other_key,)))
        return {"ok": True}

    def delete_issue_link(self, link_id, key=None, other_key=None):
        self.provider.delete(f"/rest/api/2/issueLink/{link_id}")
        for k in (key, other_key):
            if k:
                self._invalidate_ticket(k, links=True)
        self._record_mutation(MutationEvent(
            "link", key or other_key or "", changed_fields=("issuelinks",),
            related_keys=tuple(k for k in (key, other_key) if k)))
        return {"ok": True}

    def add_remote_link(self, key, url, title="", relationship=""):
        """원격 링크(Confluence 문서·웹 링크) 추가 — '관련문서'에 붙는다.
        globalId 를 URL 로 두면 같은 문서를 다시 걸어도 한 줄로 갱신된다(실 Jira 동작)."""
        url = (url or "").strip()
        if not url:
            raise ValueError("URL 이 필요합니다.")
        body = {"globalId": url,
                "object": {"url": url, "title": (title or "").strip() or url}}
        if relationship:
            body["relationship"] = relationship
        res = self.provider.post_json(f"/rest/api/2/issue/{key}/remotelink", body)
        self._invalidate_ticket(key, documents=True)
        self._record_mutation(MutationEvent(
            "document", key, changed_fields=("remotelinks",)))
        return res or {"ok": True}

    def delete_remote_link(self, key, link_id):
        self.provider.delete(f"/rest/api/2/issue/{key}/remotelink/{link_id}")
        self._invalidate_ticket(key, documents=True)
        self._record_mutation(MutationEvent(
            "document", key, changed_fields=("remotelinks",)))
        return {"ok": True}

    def comment_source(self, key, comment_id):
        """코멘트 원본 → 에디터용 HTML. 수정 로드 시 사용. 없으면 None.
        (단건 GET을 우선하고, 지원하지 않는 서버에서만 작은 페이지로 찾는다.)
        comment_format=html(prod) 이면 원본이 이미 HTML 이라 정화만, wiki 면 wiki_to_html."""
        from app.content.wikihtml import wiki_to_html
        from app.jira.comment_detail import read_raw_comment
        c = read_raw_comment(self, key, comment_id)
        if c is None:
            return None
        body = c.get("body") or ""
        if self._comment_fmt() == "html":
            # description 수정로드와 같은 형태 — 체크박스를 다시 살려 에디터가 태스크리스트로 든다.
            html = lift_mentions_html(sanitize_html(_revive_checkboxes(body))) if body.strip() else ""
        else:
            # html_to_wiki가 태스크 항목을 체크박스 문단으로 저장한다. wiki_to_html만
            # 호출하면 그 문단이 이스케이프된 글자가 되어 수정 진입에서 체크리스트가
            # 사라지므로, 본문 표시 경로와 같은 복원기를 거친다.
            html = _revive_checkboxes(wiki_to_html(body, self._mention_name))
            html = self._resolve_wiki_attachment_images(key, html)
        # 읽기용 코멘트와 마찬가지로 첨부 이미지는 앱의 인증 프록시를 거쳐야 한다.
        # prod HTML 원본에는 /secure/attachment/... 가 남아 있는데 이를 그대로 에디터에
        # 주면 브라우저가 localhost/secure/... 로 해석해, 게시 후에는 보이던 이미지가
        # 수정 진입 순간 엑박이 된다. 저장 시 comment_field_value()가 다시 원본 URL로
        # 되돌리므로 프록시된 편집 HTML을 반환해도 왕복 저장은 안정적이다.
        html = self._proxy_media(html)
        return {"id": str(comment_id), "html": html}

    def _resolve_wiki_attachment_images(self, key, html, *, attachments=None):
        """wiki의 ``!파일명!`` 이미지를 현재 티켓 첨부의 실제 content URL로 연결한다."""
        if "<img" not in (html or ""):
            return html
        try:
            fields = ({"attachment": attachments} if attachments is not None else
                      (self.get_issue(key).get("fields") or {}))
            by_name = {str(a.get("filename") or ""): str(a.get("content") or "")
                       for a in (fields.get("attachment") or []) if a.get("content")}
        except Exception:
            return html
        if not by_name:
            return html

        def replace(match):
            src = unescape(match.group(2) or "")
            # URL/절대경로는 이미 해석된 값이다. wiki converter가 만든 순수 파일명만 연결한다.
            if "/" in src or ":" in src:
                return match.group(0)
            resolved = by_name.get(src)
            if not resolved:
                return match.group(0)
            # jira820은 in-process 호스트(testserver)를 절대 URL로 돌려준다. 브라우저가 그 호스트로
            # 직접 갈 수 없으므로 dev에서는 provider가 이해하는 상대 첨부 경로로 되돌린다.
            if self.env != "prod" and resolved.startswith(("http://", "https://")):
                resolved = urlparse(resolved).path
            return match.group(1) + escape(resolved, quote=True) + match.group(3)

        return re.sub(r'(<img\b[^>]*\bsrc=")([^"]*)(")', replace, html, flags=re.I)

    def ticket_badge(self, key):
        """티켓 인라인 뱃지·호버용 경량 상세. 없으면 None.

        전부 ``get_issue_light``의 ``issueL`` 캐시를 사용한다. Sub-Task의 Epic을 찾을 때 부모와
        Epic을 추가로 읽어도 이미 티켓 다이얼로그/목록이 데운 캐시를 재사용하며 renderedFields나
        description을 요청하지 않는다.
        """
        try:
            return self._ticket_badge_strict(key)
        except Exception:
            return None

    def _ticket_badge_strict(self, key, *, strict_cache=False):
        """``ticket_badge`` without suppressing a primary issue/auth/transport failure.

        User-facing badge lookups remain best-effort, but ancestry and the long-lived Epic
        metadata cache need to tell a real empty result apart from a failed Jira read.
        """
        raw = self.get_issue_light(
            key, strict=strict_cache)        # 전체 캐시 있으면 재사용, 없으면 경량
        return self._ticket_badge_from_raw(key, raw)

    def _ticket_badge_from_raw(self, key, raw):
        if not isinstance(raw, dict) or "fields" not in raw:
            return None
        f = raw.get("fields") or {}
        st = f.get("status") or {}
        a = f.get("assignee") or {}
        issue_type = f.get("issuetype") or {}
        nf = self.s.epic_name_field_id
        enf = self.s.epic_link_field_id
        epic_key = (f.get(enf) if enf else None) or None
        parent_key = (f.get("parent") or {}).get("key")
        # Sub-Task에는 Epic Link가 직접 없고 부모 Task에 있다.
        if not epic_key and parent_key:
            try:
                pf = (self.get_issue_light(parent_key) or {}).get("fields") or {}
                epic_key = (pf.get(enf) if enf else None) or None
            except Exception:
                epic_key = None
        epic_summary = None
        if epic_key:
            try:
                meta = self.epic_metadata(epic_key)
                epic_summary = ((meta or {}).get("epicName")
                                or (meta or {}).get("summary")
                                or (meta or {}).get("title"))
            except Exception:
                pass
        return {
            "key": raw.get("key", key),
            "summary": f.get("summary", ""),
            # Epic Name(단축어) 커스텀필드 — 뱃지 라벨은 **Epic Name → Summary → 키** 순으로 쓴다.
            "epicName": (f.get(nf) if nf else None) or None,
            "type": issue_type.get("name", ""),
            "isSubtask": bool(issue_type.get("subtask")),
            "status": st.get("name", ""),
            "statusCategory": _norm_cat((st.get("statusCategory") or {}).get("key")),
            "assignee": real_name(a.get("displayName") or a.get("name")) or None,
            "epicKey": epic_key,
            "epicSummary": epic_summary,
            # 마감·완료일 — 하위 Task 목록이 '언제까지'를 같이 보여 준다. 이미 받아 온 필드라
            # 왕복이 늘지 않는다(뱃지 하나 때문에 다시 묻지 않는다).
            "due": f.get("duedate") or None,
            "updated": f.get("updated") or None,
            "resolved": f.get("resolutiondate") or None,
            # 우선순위 — 하위 목록의 첫 칸. 이름과 등급을 함께 준다(그림은 등급, 툴팁은 이름).
            "priority": (f.get("priority") or {}).get("name") or None,
            "priRank": _pri_rank((f.get("priority") or {}).get("name")),
            # 아래 둘은 **권한 판정 재료**다(내 티켓인가?). 표시용 이름과 달리 id 여야 한다 —
            # 표시이름은 동명이인이 있어 사람을 특정하지 못한다.
            "assigneeId": a.get("name") or a.get("key") or None,
            "reporterId": ((f.get("reporter") or {}).get("name")
                           or (f.get("reporter") or {}).get("key") or None),
        }

    def epic_metadata(self, key):
        """Return long-lived Task-card metadata for one Epic.

        The dedicated entry avoids refetching a mostly immutable Epic every time a Task filter is
        revisited.  Only successful Jira data is cached; auth/network failures never become a
        ticket-key-shaped label for twelve hours.
        """
        key = str(key or "").strip().upper()
        if not key:
            return None
        cache_key = f"epicmeta:{self.env}:{key}"
        hit = self.cache.get(cache_key)
        if self._usable_epic_metadata(hit, key):
            return hit

        # Older builds could store ``{"title": "DL-123"}`` after a failed badge lookup.  A fresh
        # key-only row would otherwise keep winning for the full 12-hour TTL.  Keep a valid stale
        # name for offline fallback, but evict malformed/key-only rows before get_or_set sees them.
        stale = self.cache.get_stale(cache_key)
        if stale is not None and not self._usable_epic_metadata(stale, key):
            self.cache.forget(cache_key)

        def produce():
            return self._fetch_epic_metadata(key)

        try:
            result, _hit = self.cache.get_or_set(cache_key, self.EPIC_META_TTL, produce)
        except _EpicMetadataUnavailable:
            return None
        return result if self._usable_epic_metadata(result, key) else None

    def _fetch_epic_metadata(self, key):
        badge = self._ticket_badge_strict(key, strict_cache=True)
        if not badge:
            raise _EpicMetadataUnavailable(key)
        title = str(badge.get("epicName") or badge.get("summary") or "").strip()
        if not title or title.casefold() == key.casefold():
            raise _EpicMetadataUnavailable(key)
        # Store enough of the same authoritative record for ancestry/WBS/search to share the
        # one 12-hour policy.  The original three fields remain backward-compatible.
        return {
            "key": key,
            "title": title,
            "summary": badge.get("summary") or None,
            "epicName": badge.get("epicName") or None,
            "status": badge.get("status") or None,
            "statusCategory": badge.get("statusCategory") or "todo",
            "assignee": badge.get("assignee") or None,
        }


    @staticmethod
    def _usable_epic_metadata(value, key=None):
        if not isinstance(value, dict):
            return False
        title = str(value.get("title") or "").strip()
        if not title:
            return False
        return not key or title.casefold() != str(key).strip().casefold()

    @staticmethod
    def _is_permission_failure(exc):
        """Identify per-ticket visibility failures without swallowing real auth/network loss."""
        if isinstance(exc, (PermissionDenied, PermissionError)) \
                or getattr(exc, "status", None) == 403:
            return True
        message = str(exc or "").lower()
        # The prod SSO provider explains its ambiguous HTTP 403 as a possible expired session.
        # Let that reach the global 401 recovery path; plain per-issue 403 remains best-effort.
        if isinstance(exc, SessionExpired) and re.search(
                r"session expired|세션 만료|login 재실행|anonymous|익명 응답", message):
            return False
        return bool(re.search(
            r"(?:http\s*)?403\b|forbidden|permission denied|not permitted|권한",
            message,
        ))

    def epic_metadata_cached_many(self, keys):
        """Return only fresh per-Epic metadata without touching Jira.

        Task streaming uses this before it emits the first card snapshot.  A still-valid title must
        be rendered immediately, while a real miss stays eligible for the independent background
        metadata request instead of holding the Task query behind an Epic badge lookup.
        """
        ordered = list(dict.fromkeys(
            str(key).strip().upper() for key in (keys or ()) if str(key or "").strip()))
        if not ordered:
            return []
        cached = self.cache.get_many((f"epicmeta:{self.env}:{key}" for key in ordered), alive=True)
        result = []
        for key in ordered:
            value = cached.get(f"epicmeta:{self.env}:{key}")
            if self._usable_epic_metadata(value, key):
                result.append(value)
                cache_key = f"epicmeta:{self.env}:{key}"
                if self.cache.get(cache_key) is None and self.cache.revalidator:
                    self._refresh_bg(cache_key, self.s.cache_ttl_seconds, lambda k=key: self._fetch_epic_metadata(k))
        return result

    def epic_metadata_many(self, keys):
        """Resolve Epic labels in one light prefetch, reusing long-lived per-Epic entries."""
        ordered = list(dict.fromkeys(
            str(key).strip().upper() for key in (keys or ()) if str(key or "").strip()))
        if not ordered:
            return []
        if revalidating():
            fresh = self.cache.get_many(f"epicmeta:{self.env}:{key}" for key in ordered)
            cached_rows = [value for key in ordered
                           if self._usable_epic_metadata(value := fresh.get(f"epicmeta:{self.env}:{key}"), key)]
        else:
            cached_rows = self.epic_metadata_cached_many(ordered)
        cached = {row["key"]: row for row in cached_rows}
        missing = [key for key in ordered if key not in cached]
        if missing:
            try:
                self.prefetch_issues(missing, light=True)
            except Exception as exc:
                # One inaccessible Epic must not hide otherwise valid Tasks.  Auth/network loss is
                # different: propagate it so the route can recover the session or report failure.
                if not self._is_permission_failure(exc):
                    raise
        result = []
        for key in ordered:
            try:
                meta = cached.get(key) or self.epic_metadata(key)
            except Exception as exc:
                if self._is_permission_failure(exc):
                    continue
                raise
            if meta:
                result.append(meta)
        return result

    def epic_metadata_title_map(self, keys, *, best_effort=False):
        """Return genuine Epic titles, shared by Workload/WBS/pickers/search.

        ``best_effort`` keeps already-known 12-hour names when a non-critical enrichment request
        fails.  Missing names are omitted; callers may display a temporary key, but that fallback
        is never promoted into ``epicmeta`` or another successful aggregate cache.
        """
        ordered = list(dict.fromkeys(
            str(key).strip().upper() for key in (keys or ()) if str(key or "").strip()))
        if not ordered:
            return {}
        try:
            rows = self.epic_metadata_many(ordered)
        except Exception:
            if not best_effort:
                raise
            # Re-read after the attempt: earlier keys may have resolved before a later one failed.
            rows = self.epic_metadata_cached_many(ordered)
        return {
            row["key"]: row["title"] for row in rows
            if self._usable_epic_metadata(row, row.get("key"))
        }

    # ── 담당자 ────────────────────────────────────────────────────────
    @ordered_ticket_mutation
    def set_assignee(self, key, user_id):
        """담당자 지정/해제. user_id 가 비면 해제(Jira 는 name=null 로 받는다)."""
        parent, epic = self._lineage_of(key)
        started = time.time()
        self.provider.put_json(f"/rest/api/2/issue/{key}/assignee",
                               {"name": user_id or None})
        self._invalidate_ticket(key)
        self._invalidate_people_views()   # 담당 변경 → 전/후 담당자의 워크로드/활동 집계가 낡는다
        self._record_mutation(MutationEvent(
            "assignee", key, changed_fields=("assignee",)))
        fence = self.cache.fence()
        try:
            from app.jira.assignee_display import patch_assignee
            patch_assignee(self, key, user_id, started, parent, epic, fence=fence)
        except Exception:
            self._log_once('assignee-display', '[cache] 담당자 변경은 완료했지만 표시 캐시를 갱신하지 못했습니다.')
        return {"ok": True}

    def delete_issue(self, key, *, delete_subtasks=False):
        """티켓 삭제. 되돌릴 수 없다 — 호출부(라우트/화면)가 확인을 받는다."""
        # 삭제 후에는 Jira에서 계보를 복구할 수 없다. 관계 membership을 정확히 비우기 위해
        # 성공 전 캐시/경량 조회로 parent와 Epic을 확보한다(실패 시에는 아무 캐시도 건드리지 않음).
        parent_key, epic_key = self._lineage_of(key)
        if parent_key and not epic_key:
            _unused_parent, epic_key = self._lineage_of(parent_key)
        child_keys = []
        if delete_subtasks:
            raw = self.provider.get_json(f"/rest/api/2/issue/{key}", params={"fields": "subtasks"})
            children = (raw.get("fields") or {}).get("subtasks")
            if not isinstance(children, list) or any(not child.get("key") for child in children):
                raise ValueError("하위 티켓의 삭제 범위를 확인하지 못했습니다.")
            child_keys = [child['key'] for child in children]
        self.provider.delete(f"/rest/api/2/issue/{key}", **({"params": {"deleteSubtasks": "true"}} if delete_subtasks else {}))
        # 이 티켓의 캐시를 전부 버린다. 살아 있으면 지워진 티켓이 목록에 계속 남는다.
        for pre in ("issue", "issueL", "issueview", "comments", "attachments", "documents",
                    "remotelinks", "timeline", "changelog", "children", "related",
                    "siblings", "ancestors"):
            for target in [key, *child_keys]:
                self.cache.forget(f"{pre}:{self.env}:{target}")
        for child_key in child_keys:
            self._record_mutation(MutationEvent("delete", child_key, parent_key=key, epic_key=epic_key))
        self.cache.forget(f"epicmeta:{self.env}:{key}")
        self._invalidate_direct_child_views(key, membership=True)
        self._invalidate_direct_child_views(parent_key, membership=True)
        # SubTask 삭제는 Task의 membership만 바꾼다. 그 Task가 속한 Epic의 Task 목록까지
        # 버리지는 않고 WBS 파생 트리만 다시 조립한다. 최상위 Task 삭제일 때만 Epic membership 변경.
        self._invalidate_direct_child_views(epic_key, membership=not bool(parent_key))
        self._invalidate_lineage(parent_key, epic_key)
        self._invalidate_people_views()   # 삭제된 티켓이 담당자 워크로드/활동에 계속 잡히지 않게
        self._record_mutation(MutationEvent(
            "delete", key, parent_key=parent_key, epic_key=epic_key))
        return {"ok": True, "deletedKeys": [key, *child_keys]}

    def ticket_view(self, key, fresh=False, *, detail="full", include_description=None,
                    include_comments=False):
        """티켓 상세 다이얼로그용 리치 뷰 — 없으면 None. description 은 항상 정화된 안전 HTML.

        fresh=True 면 캐시를 건너뛰고 상류를 직접 본다(본문 편집 시작·충돌 감시).
        detail은 응답 조립만 제한하며 원본 조회·캐시는 그대로 공유한다.
        """
        wants_description = detail != "summary" if include_description is None else include_description
        field_context = None
        if include_description is None and not include_comments:
            raw = self._get_issue_view(key, fresh=fresh)
        else:
            import json
            from app.jira.body_search import known_key_search, search_body_page, ticket_field_context
            key = str(key).strip().upper()
            field_context = ticket_field_context(self)
            requested = self._issue_fields(light=True).split(",")
            if wants_description:
                requested.append("description")
            if include_comments:
                requested.append("comment")
            with read_scope(cache_mode="live" if fresh else None) as sources:
                with known_key_search([key]):
                    page = search_body_page(self, "key = " + json.dumps(key), start_at=0,
                        max_results=1, fields=",".join(requested), light=False)
            for source in sources:
                note_read(source)
            raw = next((row for row in page.get("issues", []) if row.get("key") == key), None)
        if not raw:
            return None
        description_too_large = wants_description and any(
            encoded_size((raw.get(section) or {}).get("description")) > self.UI_DESCRIPTION_MAX_BYTES
            for section in ("fields", "renderedFields"))
        if description_too_large:
            # Keep the canonical source untouched. The UI receives an explicit omission,
            # before wiki conversion, sanitizer, sections, edit HTML or media expansion.
            raw = {**raw, "fields": {**(raw.get("fields") or {}), "description": ""},
                   "renderedFields": {**(raw.get("renderedFields") or {}), "description": ""}}
        if wants_description and (include_description is not None or include_comments):
            source_description = (raw.get("fields") or {}).get("description")
            if isinstance(source_description, str) and self._description_fmt() == "wiki" and not _looks_like_html(source_description):
                from app.content.wikihtml import wiki_to_html
                html = flatten_mentions_html(wiki_to_html(source_description, self.display_name_cached))
                filenames = re.findall(r'<img\b[^>]*\bsrc="([^"/:]+)"', html, re.I)
                if filenames:
                    from app.auth.base import QueryStateChanged
                    with read_scope(cache_mode="live" if fresh else None) as attachment_sources:
                        with known_key_search([key]):
                            attachment_page = search_body_page(self, "key = " + json.dumps(key),
                                max_results=1, fields="key,updated,attachment", light=False)
                    for source in attachment_sources:
                        note_read(source)
                    field_context.check()
                    attachment_issue = next((row for row in attachment_page.get("issues", []) if row.get("key") == key), None)
                    version = (raw.get("fields") or {}).get("updated")
                    if (not attachment_issue or not version or
                            (attachment_issue.get("fields") or {}).get("updated") != version):
                        raise QueryStateChanged("Ticket changed while resolving description attachments. Retry the ticket read.")
                    attachments = (attachment_issue.get("fields") or {}).get("attachment")
                    if not isinstance(attachments, list):
                        raise ValueError("Jira did not return the requested description attachment metadata.")
                    html = self._resolve_wiki_attachment_images(key, html, attachments=attachments)
                raw = {**raw, "renderedFields": {**(raw.get("renderedFields") or {}), "description": html}}
        representation = ("summary" if not wants_description else
                          "read" if detail == "summary" else detail)
        view = _build_ticket_view(raw, self.s.sp_field_id, self.s.jira_base,
                                  self.s.epic_link_field_id, self.s.epic_name_field_id, detail=representation)
        if description_too_large:
            view.update(descriptionTooLarge=True, descriptionUrl=view.get("url") or f"{self.s.jira_base}/browse/{key}")
        if include_comments:
            from app.jira.comment_snapshot import embedded_comment_rows, embedded_comment_coverage
            comment_value = (raw.get("fields") or {}).get("comment")
            comments = embedded_comment_rows(comment_value)
            view.update(comments=comments if comments is not None else [], commentsRequested=True,
                        commentsCoverage=embedded_comment_coverage(comment_value, key),
                        commentsMissingKeys=[key] if comments is None else [])
        if wants_description and (include_description is not None or include_comments):
            view.update(descriptionRequested=True, descriptionMissingKeys=(
                [] if "description" in (raw.get("fields") or {}) else [key]))
        # 권한·projection에 따라 issue 응답의 사용자 객체가 username만 담는 경우가 있다. 필드
        # 트리거에 그 id가 그대로 보이지 않도록 기존 장기 user 캐시로 표시명을 보강한다.
        fields = raw.get("fields") or {}
        for field in ("assignee", "reporter"):
            user = fields.get(field) or {}
            uid = user.get("name") or user.get("key") or ""
            display = user.get("displayName") or ""
            if uid and (not display or str(display).casefold() == str(uid).casefold()):
                display = self._display_name(uid)
            if display:
                view[field] = real_name(display) or uid
                view[field + "Display"] = display
        # 화면 표시형 user-hover 앵커는 그대로 유지하고, 편집기에만 TipTap mention 노드를 준다.
        # 같은 descriptionHtml을 양쪽에 쓰면 수정 진입 때 일반 링크로 파싱돼 재저장 후 파란 링크가 된다.
        if wants_description and detail in ("full", "edit"):
            view["descriptionEditHtml"] = self._description_edit_html(view["descriptionHtml"])
        if wants_description and detail in ("full", "read", "summary"):
            view["descriptionHtml"] = self._proxy_media(view["descriptionHtml"])
        elif wants_description and detail == "edit":
            del view["descriptionHtml"]
        if wants_description and detail in ("full", "edit"):
            view["descriptionEditHtml"] = self._proxy_media(view["descriptionEditHtml"])
        # 섹션은 프록시 이전 HTML 에서 잘렸다 — 이미지가 든 섹션도 프록시를 타야 한다
        if wants_description and detail == "full":
            for sec in view.get("descriptionSections") or []:
                sec["html"] = _lazy_read_images(self._proxy_media(sec["html"]))
            _log_sections(key, view)
        if wants_description and "descriptionHtml" in view:
            view["descriptionHtml"] = _lazy_read_images(view["descriptionHtml"])
        if description_too_large:
            # Empty source HTML can still produce a structural empty section.
            # An omitted field has no editor body or display sections at all.
            for name in ("descriptionHtml", "descriptionEditHtml"):
                if name in view:
                    view[name] = ""
            if "descriptionSections" in view:
                view["descriptionSections"] = []
        if field_context is not None:
            field_context.check()
        return view

    # ── 계보(좌측 스파인 패널) — 조상 체인 + 형제 ──
    # 모든 조회는 티켓단위 캐시(get_issue / epic_children write-through)를 재사용하고,
    # 조립 결과도 ancestors|siblings:{env}:{key} 로 캐시한다.
    def _lineage_node(self, key, pct=None, *, strict=False):
        b = self._ticket_badge_strict(key) if strict else self.ticket_badge(key)
        if not b:
            return None
        return {"key": b["key"], "summary": b["summary"], "type": b["type"],
                "status": b["status"], "statusCategory": b["statusCategory"],
                "assignee": b["assignee"], "pct": pct,
                # Epic 노드는 뱃지/칩이 Epic Name(단축어)→Summary→키 순으로 라벨하도록 함께 싣는다.
                "epicName": b.get("epicName")}

    def _epic_lineage_node(self, key, pct=None):
        """Build an Epic ancestor from the shared long-lived metadata record."""
        meta = self.epic_metadata(key)
        if not meta:
            return None
        return {
            "key": meta["key"],
            "summary": meta.get("summary") or meta["title"],
            "type": "Epic",
            "status": meta.get("status"),
            "statusCategory": meta.get("statusCategory") or "todo",
            "assignee": meta.get("assignee"),
            "pct": pct,
            "epicName": meta["title"],
        }

    def _refresh_ancestor_epic_labels(self, nodes):
        """Overlay cached relationship rows with current shared Epic metadata.

        Ancestor structure may safely stay in its 15-minute SWR cache, while an Epic rename
        invalidates only the exact ``epicmeta`` entry.  This read-time projection prevents that
        composite cache from keeping an old name and preserves its known label if refresh fails.
        """
        result = [dict(node) for node in (nodes or [])]
        epic_keys = [
            node.get("key") for node in result
            if node.get("key") and str(node.get("type") or "").casefold() == "epic"
        ]
        names = self.epic_metadata_title_map(epic_keys, best_effort=True)
        for node in result:
            name = names.get(str(node.get("key") or "").upper())
            if name:
                node["epicName"] = name
        return result

    def _parent_pct(self, key):
        """부모(Task/Story)의 진척 — 자식 Sub-Task 완료 개수 비율(%). 자식 없으면 None."""
        try:
            subs = (self.get_issue(key).get("fields") or {}).get("subtasks") or []
        except Exception:
            return None
        if not subs:
            return None
        done = sum(1 for s in subs
                   if _norm_cat(((((s.get("fields") or {}).get("status") or {})
                                  .get("statusCategory")) or {}).get("key")) == "done")
        return round(done * 100 / len(subs))

    def ticket_ancestors(self, key):
        """조상 체인(위→아래): Sub-Task → [epic, parent] / Story·Task·Bug → [epic] / Epic → [].
        각 노드에 진척률(pct)까지 얹는다 — Epic 은 SP 롤업, 부모는 Sub-Task 완료 비율."""
        def build():
            try:
                f = self.get_issue(key, strict=True).get("fields") or {}
            except Exception as exc:
                if self._is_permission_failure(exc):
                    raise _UncacheableAncestors([]) from exc
                raise
            parent_key = (f.get("parent") or {}).get("key")
            epic_key = f.get(self.s.epic_link_field_id)
            chain = []
            incomplete = False
            if parent_key:                      # Sub-Task: 부모의 Epic Link 를 조부모로 함께
                try:
                    epic_key = (self.get_issue(parent_key, strict=True).get("fields")
                                or {}).get(self.s.epic_link_field_id)
                except Exception as exc:
                    if self._is_permission_failure(exc):
                        incomplete = True
                        epic_key = None
                    else:
                        raise
                if epic_key:
                    chain.append((epic_key, self._epic_pct(epic_key), True))
                chain.append((parent_key, self._parent_pct(parent_key), False))
            elif epic_key:
                chain.append((epic_key, self._epic_pct(epic_key), True))
            nodes = []
            for ancestor_key, pct, is_epic in chain:
                try:
                    node = (self._epic_lineage_node(ancestor_key, pct) if is_epic
                            else self._lineage_node(ancestor_key, pct, strict=True))
                except Exception as exc:
                    if self._is_permission_failure(exc):
                        incomplete = True
                        continue
                    raise
                if node:
                    nodes.append(node)
                else:
                    # A known relation whose current response has no usable label is not proof
                    # that the relation disappeared.  Return what is known, but retry next time.
                    incomplete = True
            issue_type = ((f.get("issuetype") or {}).get("name") or "").lower()
            if (not incomplete and not epic_key and issue_type != "epic"
                    and _comp_of(f) != VOC_COMPONENT):
                # Keep lineage visible for unlinked work instead of making an empty result
                # indistinguishable from a loading failure. A virtual node cannot be opened.
                nodes.insert(0, {"key": None, "summary": "Epic 없음", "type": "Epic",
                                 "status": None, "statusCategory": None, "assignee": None,
                                 "pct": None, "virtual": True})
            if not incomplete and not nodes and _comp_of(f) == VOC_COMPONENT:
                # VoC 는 Epic/부모에 안 붙는 경우가 많아 계보가 통째로 비어 버린다.
                # 실제 티켓은 아니지만 '어디 소속인지' 는 보여주는 게 낫다 → 가상 상위 노드.
                nodes = [{"key": None, "summary": VOC_COMPONENT, "type": "VoC",
                          "status": None, "statusCategory": None, "assignee": None,
                          "pct": None, "virtual": True}]
            if incomplete:
                raise _UncacheableAncestors(nodes)
            return nodes
        try:
            nodes = self._swr(f"ancestors:{self.env}:{key}", build)
        except _UncacheableAncestors as exc:
            nodes = exc.value
        return self._refresh_ancestor_epic_labels(nodes)

    def _epic_pct(self, epic_key):
        try:
            return round(self.epic_progress_one(epic_key).get("progressPct") or 0)
        except Exception:
            return None

    def ticket_siblings(self, key):
        """형제 = 같은 부모(Sub-Task) 또는 같은 Epic(Story/Task/Bug)을 공유하는 티켓들.
        현재 티켓도 포함하고 current=True 로 표시(‘5개 중 2번째’ 위치 파악용). Epic 은 [].

        ★ 형제 목록은 **그룹(부모/Epic)별로 공유 캐시**한다 — 각 티켓이 제 형제 목록을 따로 들면
        한 형제가 바뀔 때 나머지 형제 캐시가 전부 낡아, 부모 하나만 무효화해선 안 갱신된다.
        그룹(siblings:{env}:sub:{부모} 또는 :epic:{에픽}) 하나만 캐시하고, '현재' 표시는 **읽을 때**
        단다(그래야 _invalidate_lineage 가 그룹 키 하나만 비우면 형제 전원의 뷰가 갱신된다)."""
        try:
            f = self.get_issue_light(key).get("fields") or {}         # parent·epic_link 만 보면 됨(경량)
        except Exception:
            return []
        parent_key = (f.get("parent") or {}).get("key")
        if parent_key:                          # Sub-Task → 부모의 subtasks (그룹=부모)
            def build():
                subs = (self.get_issue_light(parent_key).get("fields") or {}).get("subtasks") or []
                return [{"key": s.get("key"),
                         "summary": (s.get("fields") or {}).get("summary") or s.get("key"),
                         "type": (((s.get("fields") or {}).get("issuetype")) or {}).get("name", "Sub-Task"),
                         "statusCategory": _norm_cat(((((s.get("fields") or {}).get("status") or {})
                                                       .get("statusCategory")) or {}).get("key")),
                         "component": None} for s in subs if s.get("key")]
            rows = self._swr(f"siblings:{self.env}:sub:{parent_key}", build)
        else:                                   # Story/Task/Bug → 같은 Epic 자식 (그룹=Epic)
            epic_key = f.get(self.s.epic_link_field_id)
            if not epic_key:
                return []

            def build():
                raws = self._search(f'"Epic Link" = {epic_key}',
                                    cache_key=f"epic_children:{self.env}:{epic_key}")
                out = []
                for it in raws:
                    ff = it.get("fields") or {}
                    out.append({"key": it.get("key"),
                                "summary": ff.get("summary") or it.get("key"),
                                "type": (ff.get("issuetype") or {}).get("name", ""),
                                "statusCategory": _norm_cat(((ff.get("status") or {})
                                                             .get("statusCategory") or {}).get("key")),
                                "component": _comp_of(ff)})
                return out
            rows = self._swr(f"siblings:{self.env}:epic:{epic_key}", build)
        # '현재' 표시는 **읽을 때** 단다(그룹 캐시는 공유, current 만 티켓별로 다르다).
        return [dict(r, current=(r.get("key") == key)) for r in rows]

    # ── 티켓 타임라인(변경 이력 + 코멘트) ──
    # '중요 알림'만 남긴다: 생성 / 상태 / 담당자 / 해결 / 우선순위 / 마감 / 소속 / 스프린트 + 댓글.
    # description·summary·labels·attachment·Rank 같은 잡음은 제외(설명 수정으로 타임라인이 묻히지 않게).
    TIMELINE_FIELDS = {"status", "assignee", "resolution", "priority",
                       "duedate", "epic link", "parent", "sprint"}

    CHILD_SCAN_LIMIT = 20        # 자손 상태변경 **스캔** 상한(타임라인 — 자식 1명당 changelog 1회, cold 비용 방어)
    CHILD_DISPLAY_LIMIT = 300    # 하위 목록 **표시** 상한. 검색이 경량(1회)+뱃지 배치라 넉넉히 보여도 싸다.
    TIMELINE_CACHE_LIMIT = 1000  # Display history's largest public window; evidence paging is separate.
    DISPLAY_CHANGELOG_MAX_BYTES = 4 * 1024 * 1024

    def prefetch_changelogs(self, keys):
        """여러 티켓의 이력을 **검색 한 번**으로 받아 changelog 캐시에 채운다.

        타임라인은 '자손의 상태 변경'까지 모으느라 자식 수만큼 낱개 조회를 했다.
        prod(SSO)는 직렬이라 자식 20개면 그대로 20 × 왕복이다.
        검색도 expand=changelog 를 지원하므로 한 번에 받아 채워둔다.
        """
        env = self.env
        # 검색이 expand=changelog 를 무시하는 인스턴스가 있다(jira820 이 그렇다).
        # 그런 곳에서 계속 시도하면 매번 **헛도는 왕복**만 늘어난다 → 한 번 확인하고 기억한다.
        cap = f"cap:search_changelog:{env}"
        if self.cache.get(cap) is False:
            return
        miss = [k for k in dict.fromkeys(keys)
                if k and self.cache.get(f"changelog:{env}:{k}") is None]
        if len(miss) < 2:
            return
        for i in range(0, len(miss), self.ISSUE_BATCH):
            chunk = miss[i:i + self.ISSUE_BATCH]
            try:
                data = self._query_page(
                    "key in (%s)" % ",".join(chunk), "created,reporter",
                    start_at=None, max_results=len(chunk), expand="changelog")
            except (SessionExpired, UpstreamUnavailable):
                raise
            except Exception:
                return
            got = data.get("issues") or []
            if got and all(r.get("changelog") is None for r in got):
                self.cache.set(cap, False, self.STATUS_CATS_TTL)   # 미지원 — 다시 시도하지 않는다
                return
            for raw in got:
                k = raw.get("key")
                # ★ changelog 키가 아예 없으면 검색이 expand 를 무시한 것이다.
                #   그대로 캐시하면 '이력 없음'을 굳혀 자손 상태변경이 통째로 사라진다
                #   → 채우지 않고 개별 조회(_changelog)에 맡긴다.
                if not k or raw.get("changelog") is None:
                    continue
                if encoded_size(raw["changelog"]) > self.DISPLAY_CHANGELOG_MAX_BYTES:
                    raise UpstreamBusy("이력이 커서 Jira에서 확인해야 합니다.")
                f = raw.get("fields") or {}
                self.cache.set(f"changelog:{env}:{k}", {
                    "created": f.get("created"), "reporter": f.get("reporter") or {},
                    "histories": (raw.get("changelog") or {}).get("histories") or [],
                }, self.s.cache_ttl_seconds)

    def _changelog(self, key):
        """티켓 원본 이력 {created, reporter, histories} — 티켓단위 캐시.
        본인 타임라인과 '부모의 자손 스캔'이 같은 캐시를 공유한다."""
        def do():
            raw = self.provider.get_json(
                f"/rest/api/2/issue/{key}",
                params={"expand": "changelog", "fields": "created,reporter"})
            if self._looks_anonymous(raw):
                raise SessionExpired("Jira 이력 응답이 익명 세션을 나타냅니다.")
            if not isinstance(raw, dict) or not isinstance(raw.get("changelog"), dict):
                raise UpstreamUnavailable("Jira 이력 응답을 확인할 수 없습니다.")
            if not isinstance(raw["changelog"].get("histories"), list):
                raise UpstreamUnavailable("Jira 이력 응답을 확인할 수 없습니다.")
            if encoded_size(raw["changelog"]) > self.DISPLAY_CHANGELOG_MAX_BYTES:
                raise UpstreamBusy("이력이 커서 Jira에서 확인해야 합니다.")
            f = raw.get("fields") or {}
            return {"created": f.get("created"), "reporter": f.get("reporter") or {},
                    "histories": (raw.get("changelog") or {}).get("histories") or []}
        cache_key = f"changelog:{self.env}:{key}"
        value = self.cache.get_or_set(cache_key, self.s.cache_ttl_seconds, do)[0]
        if not isinstance(value, dict) or not isinstance(value.get("histories"), list):
            # Earlier versions cached transport/auth failures as {}. They are not
            # usable stale history and must not hide a new authentication failure.
            self.cache.forget(cache_key)
            return self.cache.refresh(cache_key, self.s.cache_ttl_seconds, do)
        if encoded_size(value) > self.DISPLAY_CHANGELOG_MAX_BYTES:
            raise UpstreamBusy("이력이 커서 Jira에서 확인해야 합니다.")
        return value

    def confluence_search(self, cql, start=0, limit=50):
        """UI/Agent/MCP share Confluence query authentication and complete-result caching."""
        from app.jira.confluence_service import search
        return search(self, cql, start, limit)

    def confluence_page(self, cid, expand="body.storage", strict=False):
        """Confluence 페이지 원본 조회 — **base 를 붙이는 한 곳**.

        prod 는 Confluence 가 Jira 와 다른 호스트라 상대 경로를 쓰면 Jira 로 날아가 죽는다
        (RAG 색인이 prod 에서만 문서 본문을 조용히 빠뜨리던 원인). 검색 경로가 이미
        `confluence_base` 를 붙이고 있으므로 조회 경로도 같은 규칙을 쓴다.
        """
        if not cid:
            return {}
        from app.jira.confluence_service import page
        try:
            return page(self, cid, expand)
        except Exception:
            if strict:
                raise
            return {}

    def ticket_field_history(self, key, limit=20):
        """**필드 종류를 가리지 않는** 변경 이력 — [{date, author, field, from, to}].

        `ticket_timeline` 은 화면용이라 allow-list(TIMELINE_FIELDS)로 status·assignee 등만
        남긴다. 그런데 사내 운영에서 알고 싶은 변경은 대개 그 밖이다 — 적재주기·보존기간·
        스키마 같은 **데이터 자산 속성**. 그건 changelog 원문에는 있으니 여기서 그대로 준다.
        (화면 타임라인은 건드리지 않는다 — 거기 노이즈를 늘리자는 얘기가 아니다.)
        """
        cl = self._changelog(key) or {}
        rows = []
        for h in (cl.get("histories") or []):
            who = (h.get("author") or {}).get("displayName") or (h.get("author") or {}).get("name")
            when = str(h.get("created") or "")[:10]
            for it in (h.get("items") or []):
                rows.append({"date": when, "author": real_name(who) if who else "",
                             "field": it.get("field") or "",
                             "from": it.get("fromString"), "to": it.get("toString")})
        rows.sort(key=lambda r: r["date"])
        return rows[-int(limit or 20):]

    def _direct_child_cache_key(self, key):
        return f"childkeys:v1:{self.env}:{str(key or '').strip().upper()}"

    @staticmethod
    def _known_subtask_keys(issue):
        """Only a known non-Epic type and complete, well-formed subtasks prove membership."""
        fields = (issue or {}).get("fields")
        if not isinstance(fields, dict):
            return None
        kind = fields.get("issuetype")
        name = kind.get("name") if isinstance(kind, dict) else None
        if not isinstance(name, str) or not name.strip() or name.strip().casefold() == "epic":
            return None
        children = fields.get("subtasks")
        if not isinstance(children, list) or any(
            not isinstance(child, dict) or not isinstance(child.get("key"), str)
            or not child["key"].strip() for child in children
        ):
            return None
        return list(dict.fromkeys(child["key"].strip().upper() for child in children))

    def _fetch_agile_epic_children(self, epic_key):
        """Fetch a complete Agile Epic membership without turning a partial page into empty.

        Some Jira DC installations return no rows for ``"Epic Link" = KEY`` even though the
        Agile endpoint can see the children.  That endpoint is paginated too: its server-side
        page cap may be lower than the requested 100, so advancing by the requested size silently
        skips rows.  Every page must also agree on ``total``; otherwise a changing or malformed
        response is not an authoritative membership and must never enter ``childkeys``.

        Valid pages still warm ``issueL`` immediately.  Thus a later-page failure preserves useful
        ticket rows for the retry while the incomplete relationship itself remains uncached.
        """
        path = f"/rest/agile/1.0/epic/{epic_key}/issue"
        page_size = 100
        start = 0
        total = None
        rows = []
        seen = set()

        while total is None or start < total:
            params = {
                "fields": self._issue_fields(light=True),
                "startAt": start,
                "maxResults": page_size,
            }
            data = self.provider.get_json(path, params=params)
            if (not isinstance(data, dict) or not isinstance(data.get("issues"), list)) \
                    and self._note_bad_field(data):
                params["fields"] = self._issue_fields(light=True)
                data = self.provider.get_json(path, params=params)

            if self._looks_anonymous(data):
                raise SessionExpired("익명 응답(Agile Epic 자식) — 세션 끊김(재인증 필요).")
            if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
                messages = " ".join((data or {}).get("errorMessages") or []) \
                    if isinstance(data, dict) else str(data or "")
                if re.search(r"(?:http\s*)?403\b|forbidden|permission|not permitted|권한", messages,
                             re.I):
                    raise PermissionDenied(path, messages)
                raise UpstreamUnavailable(
                    messages or "Jira Agile Epic 자식 응답 형식이 올바르지 않습니다.")

            page_start = data.get("startAt")
            page_total = data.get("total")
            if (isinstance(page_start, bool) or not isinstance(page_start, int)
                    or page_start != start):
                raise UpstreamUnavailable("Jira Agile Epic 자식 페이지 위치가 일치하지 않습니다.")
            if (isinstance(page_total, bool) or not isinstance(page_total, int)
                    or page_total < 0):
                raise UpstreamUnavailable("Jira Agile Epic 자식 전체 개수를 확인할 수 없습니다.")
            if total is None:
                total = page_total
            elif page_total != total:
                raise UpstreamUnavailable("조회 중 Jira Agile Epic 자식 개수가 변경되었습니다.")

            batch = data["issues"]
            batch_keys = []
            for row in batch:
                if not isinstance(row, dict):
                    raise UpstreamUnavailable("Jira Agile Epic 자식 페이지에 잘못된 티켓이 있습니다.")
                child_key = str(row.get("key") or "").strip().upper()
                if not child_key or child_key in seen:
                    raise UpstreamUnavailable("Jira Agile Epic 자식 페이지가 중복되거나 불완전합니다.")
                seen.add(child_key)
                batch_keys.append(child_key)

            next_start = start + len(batch)
            if next_start > total or (next_start < total and not batch):
                raise UpstreamUnavailable("Jira Agile Epic 자식 페이지가 끝까지 반환되지 않았습니다.")
            if data.get("isLast") is True and next_start < total:
                raise UpstreamUnavailable("Jira Agile Epic 자식 페이지 종료 정보가 불일치합니다.")

            for child_key, row in zip(batch_keys, batch):
                rows.append(row)
                self.cache.set(f"issueL:{self.env}:{child_key}", row,
                               self.s.cache_ttl_seconds)

            start = next_start
            if start >= total:
                break

        return rows

    def _direct_child_keys_reader(self, parent_keys):
        """Batch eligible memberships; leave each caller's scalar fallback/errors unchanged."""
        parent_keys = list(dict.fromkeys(str(key or "").strip().upper() for key in parent_keys))
        fence = self.cache.fence()
        try:
            cached = self.cache.get_many(self._direct_child_cache_key(key) for key in parent_keys)
        except Exception:
            cached = {}
        read_parent = self._direct_child_parent_reader(parent_keys)

        def read(key, *, parent_issue=None, parent_type=None, limit=None):
            parent_key = str(key or "").strip().upper()
            if not parent_key:
                return []
            children = cached.get(self._direct_child_cache_key(parent_key))
            if self.cache.fence() == fence and children is not None:
                children = list(children or [])
                return children if limit is None else children[:max(0, int(limit))]
            # A scalar fallback can wait on upstream or raise. Later parents must recheck
            # eligibility after that work rather than return an earlier captured membership.
            cached.clear()
            return self.direct_child_keys(parent_key, parent_issue=parent_issue,
                                          parent_type=parent_type, limit=limit, _read_parent=read_parent)

        return read

    def _direct_child_parent_reader(self, parent_keys):
        """Select current parents inside the producer; supplied rows carry no implicit proof."""
        entries, fence = None, None

        def read(key):
            nonlocal entries, fence
            if entries is None:
                fence = self.cache.fence()
                # Probe observations include unused projections/parents. Only the tuple
                # actually consumed below belongs to this membership producer's source age.
                with read_scope():
                    entries = self._cached_issue_entries(parent_keys, light=True)
            entry = entries.get(key)
            if entry is not None and self.cache.fence() == fence:
                raw, source, cache_key = entry
                ttl = source["freshUntil"] - source["fetchedAt"]
                if self.cache._eligible(cache_key, raw, source["fetchedAt"], ttl, source["rowIdentity"]):
                    note_read(source)
                    return raw
            # A real fallback can wait or raise; later parents need a new batch/policy check.
            entries = None
            return self.get_issue_light(key, strict=True)

        return read

    def direct_child_keys(self, key, *, parent_issue=None, parent_type=None, limit=None,
                          _read_parent=None):
        """Return one shared, complete direct-child membership list.

        MyTasks can seed this cache from the parent row already returned by its main JQL. Ticket
        dialog, PMO_VIT and WBS then reuse the same membership and resolve the rows through the
        common ``issueL`` cache.  Only identities live here: status/summary edits invalidate issue
        projections without throwing away a still-correct parent membership.

        ``limit`` is a presentation concern and is applied *after* caching the complete list. An
        upstream/auth failure is allowed to escape the producer so it can never become a cached
        successful empty list; ``Cache.get_or_set`` may still serve a previously alive snapshot.
        """
        parent_key = str(key or "").strip().upper()
        if not parent_key:
            return []

        supplied = parent_issue if isinstance(parent_issue, dict) else None
        if supplied and str(supplied.get("key") or "").strip().upper() != parent_key:
            supplied = None
        read_parent = _read_parent or self._direct_child_parent_reader([parent_key])

        def protect_retained_membership():
            if supplied is not None and current_read_policy().mode == CacheMode.LIVE:
                existing = self.cache.metadata(self._direct_child_cache_key(parent_key))
                if existing and not existing["invalidated"] and not existing.get("upstreamValidated"):
                    # A delayed canonical parent can itself have request validation. It is
                    # not independent authority over an equal/newer retained membership.
                    from app.infra.cache import CacheReadPolicyError
                    raise CacheReadPolicyError("Supplied parent cannot validate the retained child membership")

        def build():
            raw = supplied
            fields = (raw.get("fields") or {}) if raw else {}
            issue_type = str(parent_type or (fields.get("issuetype") or {}).get("name") or "")
            known_type = bool(issue_type)
            # Select the parent's own payload/source together; never certify supplied bytes
            # using a later metadata lookup or the membership producer's current timestamp.
            if issue_type.casefold() != "epic":
                if known_type:
                    protect_retained_membership()
                raw = read_parent(parent_key)
                fields = (raw.get("fields") or {}) if isinstance(raw, dict) else {}
                issue_type = str((fields.get("issuetype") or {}).get("name") or issue_type)

            if issue_type.casefold() == "epic":
                rows = self._search(
                    f'"Epic Link" = {parent_key}',
                    cache_key=f"epic_children:{self.env}:{parent_key}",
                    max_results=None, light=True)
                # Preserve the older Jira Agile fallback for installations where Epic Link JQL
                # returns no rows. It is only a fallback; the normal JQL path has no hidden cap.
                if not rows:
                    rows = self._fetch_agile_epic_children(parent_key)
                candidates = [(row or {}).get("key") for row in rows]
            else:
                if not known_type:
                    protect_retained_membership()
                subtasks = fields.get("subtasks")
                if not isinstance(subtasks, list):
                    raise ValueError(f"{parent_key} direct-child membership is incomplete")
                candidates = [(row or {}).get("key") for row in subtasks]

            return list(dict.fromkeys(
                str(child_key).strip().upper() for child_key in candidates if child_key))

        children, _hit = self.cache.get_or_set(
            self._direct_child_cache_key(parent_key), self.s.cache_ttl_seconds, build)
        children = list(children or [])
        if limit is None:
            return children
        return children[:max(0, int(limit))]

    def _child_keys(self, key, limit=None):
        """Compatibility wrapper that only applies the historical timeline/display cap.

        Failures must escape: returning ``[]`` here lets the caller's derived SWR cache turn an
        unproven relationship into a fresh empty children/timeline entry.  Those callers already
        isolate panel failures and can serve their own alive stale value when one exists.
        """
        limit = self.CHILD_SCAN_LIMIT if limit is None else limit
        return self.direct_child_keys(key, limit=limit)

    STATUS_CATS_TTL = 24 * 3600           # 상태 정의는 거의 안 바뀐다

    def _status_cats(self):
        """상태명(소문자) → todo|inprogress|done.

        타임라인 상태 뱃지에 색을 주려면 카테고리가 필요한데, **상태명 하드코딩은 금지**다
        (사내 커스텀 워크플로가 많아 이름을 신뢰할 수 없다 — AGENTS.md §10).
        그래서 인스턴스의 /rest/api/2/status 를 받아 매핑한다. 실패하면 빈 맵 →
        프론트는 색 없는 중립 뱃지로 그린다(기능은 그대로).
        """
        def do():
            try:
                data = self.provider.get_json("/rest/api/2/status")
            except SessionExpired:
                raise
            except Exception:
                return {}
            out = {}
            for st in (data or []):
                nm = (st.get("name") or "").strip()
                if nm:
                    out[nm.lower()] = _norm_cat((st.get("statusCategory") or {}).get("key"))
            return out
        return self.cache.get_or_set(f"statuscats:{self.env}", self.STATUS_CATS_TTL, do)[0]

    def ticket_timeline(self, key, limit=40, defer=False, include_children=True):
        """티켓 이력 — [{kind,date,author,authorId,field,from,to,srcKey}] 최신순.
        1티어는 본인 이벤트(생성/중요 필드 변경/댓글), 2티어는 직계 자손의 상태 변경이다.

        다이얼로그 최초 표시는 ``include_children=False`` 로 1티어만 요청한다. 사용자가 명시적으로
        '하위 티켓 히스토리도 보기'를 누른 뒤에만 2티어를 별도 캐시/작업으로 만든다. ``defer`` 가
        True이고 필요한 tier가 cold면 HTTP 요청 스레드에서 기다리지 않고 저우선순위 worker로
        넘긴 뒤 None을 반환한다. 이 분리가 없으면 자식 하나의 지연이 본인 이력 표시까지 늦춘다.
        """
        cats = None

        def ev_of(h, allow, src=None):
            who = h.get("author") or {}
            out = []
            for item in (h.get("items") or []):
                fld = (item.get("field") or "").strip()
                if fld.lower() not in allow:
                    continue                             # 잡음(description 등) 제외
                frm, to = item.get("fromString"), item.get("toString")
                low = fld.lower()
                if low == "assignee":
                    # 사람 값은 화면 전체와 같은 규칙으로(표시명 첫 어절). prod 의 '홍길동 SKCC' → '홍길동'
                    frm, to = (real_name(frm) if frm else frm), (real_name(to) if to else to)
                elif low == "priority":
                    frm, to = _prio(frm), _prio(to)      # 'Unclassified' → None(화면은 '미지정')
                ev = {"kind": ("child-" if src else "") + low.replace(" ", "-"),
                      "date": h.get("created"),
                      "author": real_name(who.get("displayName") or who.get("name")),
                      "authorId": who.get("name"), "field": fld,
                      "from": frm, "to": to,
                      "srcKey": src}
                if low == "status":                      # 뱃지 색용 카테고리(없으면 중립)
                    ev["fromCat"] = (cats or {}).get((frm or "").lower())
                    ev["toCat"] = (cats or {}).get((to or "").lower())
                out.append(ev)
            return out

        def build_self():
            nonlocal cats
            cats = self._status_cats()
            own = self._changelog(key)
            rep = own.get("reporter") or {}
            def events():
                if own.get("created"):
                    yield {"kind": "created", "date": own["created"],
                           "author": real_name(rep.get("displayName") or rep.get("name")),
                           "authorId": rep.get("name"), "field": None,
                           "from": None, "to": None, "srcKey": None}
                for index, h in enumerate(own.get("histories") or []):
                    if index % 100 == 0:
                        resource_pressure.check()
                    yield from ev_of(h, self.TIMELINE_FIELDS)
                for c in self._issue_comments(key, limit=10):
                    yield {"kind": "comment", "date": c.get("date"), "author": c.get("author"),
                           "authorId": c.get("authorId"), "field": None,
                           "from": None, "to": None, "srcKey": None}
            return heapq.nlargest(self.TIMELINE_CACHE_LIMIT, events(), key=lambda e: e.get("date") or "")

        def build_children():
            nonlocal cats
            cats = self._status_cats()
            # 자손은 '상태 변경'만. 자식별 changelog는 캐시되어 재방문/자식 직접 열기에도 재사용.
            child_keys = self._child_keys(key)
            self.prefetch_changelogs(child_keys)      # 낱개 N 회 → 검색 1 회
            def events():
                for ck in child_keys:
                    resource_pressure.check()
                    for index, h in enumerate(self._changelog(ck).get("histories") or []):
                        if index % 100 == 0:
                            resource_pressure.check()
                        yield from ev_of(h, {"status"}, src=ck)
            return heapq.nlargest(self.TIMELINE_CACHE_LIMIT, events(), key=lambda e: e.get("date") or "")

        def merge(own, children):
            # Retained pre-upgrade tiers can still contain every historical event.
            # Never concatenate/sort another full-sized copy on the read path.
            return heapq.nlargest(min(limit, self.TIMELINE_CACHE_LIMIT), chain(own or [], children or []),
                                  key=lambda e: e.get("date") or "")

        # key 앞부분을 기존 invalidate prefix와 맞춘다. 출력 계약이 바뀌었으므로 v2로 옛 캐시를 격리.
        self_key = f"timeline:{self.env}:{key}:self:v2"
        children_key = f"timeline:{self.env}:{key}:children:v2"
        if defer and not current_read_policy().explicit:
            own = self._deferred_timeline_part(self_key, build_self)
            if own is None:
                return None
            if not include_children:
                return merge(own, [])

            children = self._deferred_timeline_part(children_key, build_children)
            if children is None:
                return None
            return merge(own, children)

        own = self._swr(self_key, build_self)
        if not include_children:
            return merge(own, [])
        children = self._swr(children_key, build_children)
        return merge(own, children)

    def ticket_children(self, key):
        """직계 하위 티켓(Epic→Epic Link 자식 / 그 외→Sub-Task) — ticket_badge 형태.
        _child_keys·ticket_badge 가 모두 캐시라 재방문은 무료."""
        def build():
            # 표시용은 넉넉한 상한(CHILD_DISPLAY_LIMIT) — 스캔용 20 을 쓰면 하위가 많은 Epic 이 20 개로 잘렸다.
            kids = self._child_keys(key, limit=self.CHILD_DISPLAY_LIMIT)
            self.prefetch_issues(kids, light=True)   # 뱃지만 필요 → 경량 배치(이후 badge 는 캐시 히트)
            children = []
            for child_key in kids:
                badge = self.ticket_badge(child_key)
                if badge:
                    children.append(badge)
                else:
                    self.miss_add()
            return children
        return self._swr(f"children:{self.env}:{key}", build)

    def ticket_related(self, key, limit=20, include_mentions=True):
        """관련 티켓 — 필요에 따라 두 소스를 합친다.
          (1) Jira 이슈 링크(relates to / blocks / duplicates …)  ← issuelinks 필드
          (2) 설명·코멘트에서 **언급**된 티켓                      ← /browse/KEY 링크 파싱
        티켓 다이얼로그는 (1)만 사용한다. Jira가 원문 키를 자동 링크한 것도 (2)로 보이기 때문에
        이를 관계 UI에 섞으면 새 티켓에 무관한 Task가 '언급'으로 대량 노출된다. Agent 탐색은
        본문 근거가 필요하므로 기본값은 두 소스를 유지한다."""
        def build():
            skip = {key}
            skip |= {a["key"] for a in (self.ticket_ancestors(key) or [])}
            skip |= {c["key"] for c in (self.ticket_children(key) or [])}
            found = []          # [(key, rel, via)] — 순서 유지(링크 먼저, 언급 나중)
            seen = set(skip)

            try:
                f = self.get_issue(key).get("fields") or {}
            except Exception:
                f = {}
            for ln in (f.get("issuelinks") or []):
                t = ln.get("type") or {}
                out_i, in_i = ln.get("outwardIssue"), ln.get("inwardIssue")
                other = out_i or in_i or {}
                k = other.get("key")
                if not k or k in seen:
                    continue
                seen.add(k)
                rel = _rel_label(t, bool(out_i))
                found.append((k, rel, "link"))

            if include_mentions:
                htmls = []
                try:
                    v = self.ticket_view(key)
                    if v:
                        htmls.append(v.get("descriptionHtml") or "")
                except Exception:
                    pass
                try:
                    for c in self._issue_comments(key, limit=10):
                        htmls.append(c.get("html") or "")
                except Exception:
                    pass
                for h in htmls:
                    for k in _BROWSE_KEY_RE.findall(h or ""):
                        if k in seen:
                            continue
                        seen.add(k)
                        found.append((k, "본문·코멘트에서 언급", "mention"))

            picked = found[:limit]
            self.prefetch_issues([k for k, _, _ in picked])   # 관련 티켓 원본을 한 번에
            out = []
            for k, rel, via in picked:
                b = self.ticket_badge(k)
                if b:
                    out.append(dict(b, rel=rel, via=via))
            return out
        scope = "all" if include_mentions else "links"
        return self._swr(f"related:{self.env}:{key}:v2:{scope}", build)

    def ticket_attachments(self, key):
        """첨부파일 — [{id,filename,size,mime,created,author,url,thumb,isImage}].
        url/thumb 는 prod 에서 크로스오리진·인증이 걸리므로 이미지 프록시(/api/img)를 태운다."""
        def build():
            # A rejected issue read is not an empty attachment list. Preserve the failure so
            # callers can recover authentication and SWR can retain an existing display value.
            f = self.get_issue(key).get("fields") or {}
            out = []
            for a in (f.get("attachment") or []):
                mime = a.get("mimeType") or ""
                is_img = mime.startswith("image/")
                out.append({
                    "id": str(a.get("id") or ""),
                    "filename": a.get("filename") or "(이름 없음)",
                    "size": int(a.get("size") or 0),
                    "mime": mime,
                    "created": a.get("created"),
                    "author": real_name((a.get("author") or {}).get("displayName")
                                        or (a.get("author") or {}).get("name")),
                    # 목록의 링크는 **내려받기**다(썸네일만 이미지 프록시).
                    "url": self._media_url(a.get("content") or "", download=True),
                    "thumb": self._media_url(a.get("thumbnail") or "") if is_img else None,
                    "isImage": is_img,
                })
            return out
        return self._swr(f"attachments:{self.env}:{key}", build)

    def _remote_links(self, key):
        """이슈의 원격 링크 — [{title, url}]. 실 Jira: /issue/{key}/remotelink.
        Confluence 문서 + 외부 Web link 가 섞여 온다. `remotelinks:{env}:{key}` 로 캐시."""
        def do():
            try:
                data = self.provider.get_json(f"/rest/api/2/issue/{key}/remotelink")
            except SessionExpired:
                raise
            except Exception:
                return []
            out = []
            for r in (data or []):
                obj = r.get("object") or {}
                url = (obj.get("url") or "").strip()
                if url:
                    # id 를 함께 싣는다 — 이게 있어야 화면에서 링크를 뗄 수 있다(문서 ✕).
                    # relationship/application 은 **Confluence 가 이 티켓을 언급했을 때** 자동으로
                    # 붙는 값이다("mentioned in" 등). 사람이 붙인 참고 문서와 성격이 달라 구분한다.
                    app = (r.get("application") or {})
                    out.append({"id": str(r.get("id") or ""),
                                "title": (obj.get("title") or "").strip(), "url": url,
                                "rel": (r.get("relationship") or "").strip(),
                                "app": (app.get("name") or app.get("type") or "").strip()})
            return out
        return self.cache.get_or_set(f"remotelinks:{self.env}:{key}", self.s.cache_ttl_seconds, do)[0]

    def ticket_documents(self, key, limit=20):
        """관련 문서 — 두 소스를 합친다(URL 기준 중복 제거):
          (1) 설명·코멘트에서 **언급된 Confluence 문서**  ← 본문 앵커 파싱
          (2) Jira **remote link**(Confluence 문서 · Web link)  ← /remotelink

        Web link 는 Confluence 가 아니어도 포함한다(사용자가 이슈에 건 '문서/링크'다).
        본문 언급과 remote link 가 같은 문서를 가리키면 한 번만 나온다."""
        def build():
            htmls = []
            try:
                v = self.ticket_view(key)
                if v:
                    htmls.append(v.get("descriptionHtml") or "")
            except Exception:
                pass
            try:
                for c in self._issue_comments(key, limit=10):
                    htmls.append(c.get("html") or "")
            except Exception:
                pass
            out, seen = [], set()

            def add(u, title, is_conf, link_id=None, mention=False, rel=""):
                u = _abs_url(u, self.s.confluence_base)     # 상대경로면 절대화(안 그러면 404)
                # Confluence 는 문서 정규화 키로, Web link 는 URL 로 중복 판정
                ck = _conf_key(u) if is_conf else ("web:" + u.rstrip("/").lower())
                if ck in seen:
                    return
                seen.add(ck)
                # linkId 가 있는 것만 지울 수 있다 — 본문에 **언급**된 문서는 링크가 아니라 글이라,
                # 지우려면 본문을 고쳐야 한다(화면도 그때만 ✕ 를 보인다).
                # mention=True 는 **저쪽에서 이 티켓을 언급해** 자동으로 생긴 링크다.
                # 참고하라고 사람이 붙인 문서와 성격이 다르므로 화면에서 자리를 나눈다.
                out.append({"title": title, "url": u, "linkId": link_id,
                            "mention": bool(mention), "rel": rel})

            # (1) 본문 언급 Confluence 문서
            for h in htmls:
                for href, text in _ANCHOR_RE.findall(h or ""):
                    u = unescape(href)
                    if _CONF_RE.search(u):
                        add(u, _conf_title(u, text), True)
            # (2) Jira remote link — Confluence 든 Web 이든 포함(같은 문서면 위와 중복 제거됨)
            for r in self._remote_links(key):
                u = r["url"]
                is_conf = bool(_CONF_RE.search(u))
                title = r["title"] or (_conf_title(u) if is_conf else u)
                # ★ 제목이 'page' 처럼 쓸모없으면 **문서에서 진짜 제목을 받아 온다**.
                #   옛 Confluence 링크(/pages/viewpage.action?pageId=…)에는 제목이 URL 어디에도
                #   없어서, 슬러그만 보면 영영 'page' 로 남는다. 조회는 캐시된다.
                if is_conf and _weak_title(title, u):
                    got = self.conf_title_by_id(u)          # ① 페이지 id 로 정확히
                    if not got:
                        try:
                            got = self.link_title(u)        # ② 그것도 안 되면 og:title
                        except Exception:
                            got = None
                    if got:
                        title = got
                add(u, title, is_conf, r.get("id"),
                    mention=_is_mention_link(r), rel=r.get("rel") or "")
            return out[:limit]
        return self._swr(f"documents:{self.env}:{key}", build)

    def _get_issue_view(self, key, fresh=False):
        """상세 뷰용 단일 티켓 원본 — renderedFields(HTML) 포함 요청. `issueview:{env}:{key}` 캐시.
        prod 은 renderedFields.description(HTML) 반환, mock/local(jira820)도 렌더된 HTML 제공."""
        ck = f"issueview:{self.env}:{key}"

        def fetch():
            from app.jira.body_search import MAX_BODY_RESULT_BYTES, ticket_field_context
            context = ticket_field_context(self)
            fence = self.cache.fence()
            started = time.time()
            d = self.provider.get_json(
                f"/rest/api/2/issue/{key}",
                params={"fields": self._issue_fields(), "expand": "renderedFields"})
            if encoded_size(d) > self.UI_ISSUE_SOURCE_MAX_BYTES:
                # Avoid serializing the same huge raw source into issue and issueview.
                # Carry the actual source to the UI omission guard; never cache a
                # fabricated empty description in the shared evidence namespace.
                raise _UncacheablePartial(d)
            # 이 응답은 **전체 필드**(issuelinks·attachment 포함)라, 같은 티켓의 전체 이슈 캐시도
            # 함께 데운다 → 다이얼로그의 관련(issuelinks)·첨부(attachment)·자식 조회가 재요청 없이
            # 이걸 재사용한다(경량 검색으로 issue:{key} 가 안 데워지는 걸 상쇄 + 기존 중복 제거).
            if isinstance(d, dict) and "fields" in d:
                self.cache.set_if_fence(f"issue:{self.env}:{key}", d, self.s.cache_ttl_seconds, fence)
                fields = d.get("fields") or {}
                if "description" in fields:
                    payload = {"key": d.get("key"), "updated": fields.get("updated"),
                               "description": fields["description"]}
                    # Legacy views may still display a single oversized body. Only the
                    # independently bounded shared cache is skipped in that case.
                    if encoded_size(payload) <= MAX_BODY_RESULT_BYTES:
                        try:
                            context.check()
                            context.caches["description"].store([d], started)
                        except QueryStateChanged:
                            pass  # Concurrent invalidation must never publish the old field.
            return d
        if fresh:
            # **낡은 값을 받으면 안 되는 자리**(본문 편집 시작·편집 중 충돌 감시)에서만 쓴다.
            # 평소 경로는 캐시를 먼저 주고 뒤에서 갱신한다 — 화면은 빨리 뜨지만 첫 응답이
            # 한 박자 늦다. 그 한 박자가 본문 편집에서는 '남의 수정을 덮어쓰기' 가 된다.
            fence = self.cache.fence()
            try:
                data = fetch()
            except _UncacheablePartial as exc:
                return exc.value
            if not isinstance(data, dict) or not isinstance(data.get("fields"), dict):
                return None
            if self.cache.set_if_fence(ck, data, self.s.cache_ttl_seconds, fence):
                note_read(self.cache.metadata(ck))
            return data
        # SessionExpired(401/403/5xx) 는 전파돼 라우트가 needLogin(401) 처리. 404 는 에러 바디(dict) → None.
        try:
            data, _ = self.cache.get_or_set(ck, self.s.cache_ttl_seconds, fetch)
        except _UncacheablePartial as exc:
            data = exc.value
        if not isinstance(data, dict) or "fields" not in data:
            return None       # 존재하지 않는 티켓(404 에러 바디)
        return data

    def close(self):
        # 종료는 새 provider 를 만들 이유가 없다. 특히 회로차단기 중 ``self.provider`` 접근은
        # 즉시 UpstreamUnavailable 을 내므로, 이미 만든 인스턴스만 best-effort 로 퇴역시킨다.
        provider = self._provider if self._provider_built else None
        if provider:
            try:
                provider.close()
            except Exception:
                pass
