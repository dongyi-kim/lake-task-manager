"""Preserve capability errors for the targeted Jira comment read."""
import re
from urllib.parse import urlsplit


def unsupported_comment_detail(path, status):
    return status in (404, 405, 501) and bool(re.search(
        r'/rest/api/2/issue/[^/]+/comment/[^/]+/?$', urlsplit(path).path))
