"""Fetch one complete comment without materializing an entire discussion."""
from urllib.parse import quote

from app.auth.base import SessionExpired, UpstreamResponseTooLarge, UpstreamUnavailable


def read_raw_comment(client, key, comment_id):
    comment_id = str(comment_id)
    path = '/rest/api/2/issue/' + quote(str(key), safe='') + '/comment'
    try:
        row = client.provider.get_json(path + '/' + quote(comment_id, safe=''), params={'expand': 'renderedBody'})
    except Exception as error:
        status = getattr(error, 'status', None) or getattr(getattr(error, 'response', None), 'status_code', None)
        if status not in (404, 405, 501):
            raise
    else:
        if client._looks_anonymous(row):
            raise SessionExpired('Jira 댓글 인증을 확인해 주세요.')
        if (isinstance(row, dict) and str(row.get('id')) == comment_id
                and ('body' in row or 'renderedBody' in row)
                and not any(row.get(name) for name in ('error', 'errors', 'errorMessages', 'partial', 'truncated'))):
            return row
        raise UpstreamUnavailable('댓글 상세 응답을 확인할 수 없습니다.')

    # Some installations do not expose single-comment GET. Follow small pages
    # until this ID is found; never issue the old maxResults=1000 request.
    start, total, size = 0, None, 20
    while True:
        try:
            page = client.provider.get_json(path, params={
                'startAt': start, 'maxResults': size, 'orderBy': '-created', 'expand': 'renderedBody'})
        except UpstreamResponseTooLarge:
            if size == 1:
                raise
            size = max(1, size // 2)
            continue
        if client._looks_anonymous(page):
            raise SessionExpired('Jira 댓글 인증을 확인해 주세요.')
        rows = page.get('comments') if isinstance(page, dict) else None
        count = page.get('total') if isinstance(page, dict) else None
        if (type(count) is not int or count < 0 or page.get('startAt') != start
                or not isinstance(rows, list) or len(rows) > size
                or any(not isinstance(row, dict) or not row.get('id') for row in rows)
                or len({str(row['id']) for row in rows}) != len(rows)
                or start + len(rows) > max(start, count)
                or (total is not None and count != total)
                or any(page.get(name) for name in ('error', 'errors', 'errorMessages', 'partial'))):
            raise UpstreamUnavailable('댓글 목록이 변경되었거나 응답이 불완전합니다.')
        total = count
        for row in rows:
            if str(row['id']) == comment_id:
                return row
        start += len(rows)
        if start >= total:
            return None
        if not rows:
            raise UpstreamUnavailable('댓글 목록의 다음 페이지를 확인할 수 없습니다.')
