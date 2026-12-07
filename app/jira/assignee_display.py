"""Apply the acknowledged assignee to retained display rows, without claiming fresh reads."""
from app.domain.names import real_name


def patch_assignee(client, key, user_id, started, parent, epic):
    display = client.display_name_cached(user_id) or user_id if user_id else None
    user = {'name': user_id, 'displayName': display} if user_id else None
    def patch(value):
        if isinstance(value, list):
            changed = [patch(row) for row in value]
            return [new if new is not None else old for old, new in zip(value, changed)] if any(row is not None for row in changed) else None
        if not isinstance(value, dict) or value.get('key') != key:
            return None
        if isinstance(value.get('fields'), dict):
            return {**value, 'fields': {**value['fields'], 'assignee': user}}
        return {**value, 'assigneeId': user_id or None, 'assignee': real_name(display) if display else None}
    keys = [f'{kind}:{client.env}:{key}' for kind in ('issue', 'issueL', 'issueview')]
    for owner, kind in ((parent, 'sub'), (epic, 'epic')):
        if owner:
            keys.extend((f'children:{client.env}:{owner}', f'siblings:{client.env}:{kind}:{owner}'))
    client.cache.patch_values(keys, patch, before=started, fence=client.cache.fence())
