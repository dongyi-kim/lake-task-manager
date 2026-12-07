"""Journal individual source bodies on disk; resume a lightweight clone manifest."""
from copy import deepcopy
from hashlib import sha256
import re
from urllib.parse import quote

from app.auth.base import (MutationPreflightUnavailable, SessionExpired,
                           UpstreamResponseTooLarge, UpstreamUnavailable)
from app.infra.cache_policy import read_scope
from app.jira.mutation_recovery import ABSENT, Reconciliation


class ClonePartialFailure(UpstreamUnavailable):
    uncertain = True # The aggregate is unfinished; never replace its operation ID.

    def __init__(self, cause, created, total):
        self.created, self.total, self.cause = created, total, cause
        self.status = getattr(cause, 'status', None) or (401 if isinstance(cause, SessionExpired) else 503)
        super().__init__(f'{total}건 중 {len(created)}건을 생성했습니다. 같은 요청으로 나머지 복제를 이어갈 수 있습니다.')


def _id(operation, key):
    return 'clone:' + sha256((operation + ':' + key).encode()).hexdigest()


def clone_ticket(client, key, summary, include_children, mutation_id):
    key, summary = str(key).strip().upper(), str(summary).strip()
    if not re.fullmatch(r'[A-Z][A-Z0-9_]*-\d+', key) or not summary or len(summary) > 255 or not mutation_id:
        raise ValueError('복제할 티켓과 255자 이내의 제목, 요청 ID가 필요합니다.')
    actor, _receipt = client._mutation_actor_for('issue-clone-plan', mutation_id)
    def prepare():
        try:
            with read_scope(strict=True, cache_mode='live'):
                return _plan(client, key, summary, include_children, mutation_id, actor)
        except UpstreamUnavailable as exc:
            raise MutationPreflightUnavailable('복제할 내용을 확인하지 못했습니다. 같은 요청으로 다시 시도해 주세요.') from exc
    plan = client._mutation_receipts.execute(
        kind='issue-clone-plan', mutation_id=mutation_id,
        payload={'key': key, 'summary': summary, 'children': bool(include_children), 'actor': actor},
        write=prepare, reconcile=lambda _receipt: Reconciliation(ABSENT), after_success=lambda _result: None,
        context={'actor': actor} if actor else None)
    created, mapping = [], {}
    try:
        for node in plan:
            snapshot = client._mutation_receipts.receipt('issue-clone-source', _id(mutation_id, node['source']))
            if not snapshot or snapshot.get('state') != 'success':
                raise UpstreamUnavailable('복제 원본 기록을 확인하지 못했습니다. 요청과 이미 생성된 티켓은 보존합니다.')
            fields = deepcopy(snapshot['result']['fields'])
            parent = node['parent']
            if parent in mapping:
                fields[node['relation']] = {'key': mapping[parent]} if node['relation'] == 'parent' else mapping[parent]
                parent = mapping[parent]
            result = client._create_issue_fields(fields, parent_key=parent or None, mutation_id=_id(mutation_id, node['source']))
            mapping[node['source']] = result['key']
            created.append({'sourceKey': node['source'], 'key': result['key']})
    except Exception as exc:
        if created:
            raise ClonePartialFailure(exc, created, len(plan)) from exc
        raise
    return {'ok': True, 'key': mapping[key], 'created': created}


def _plan(client, key, summary, include_children, operation, actor):
    custom = [client.s.sp_field_id, client.s.epic_link_field_id, client.s.epic_name_field_id]
    main = ['summary', 'description', 'project', 'issuetype', 'priority', 'assignee', 'duedate',
            'components', 'labels', 'parent'] + [field for field in custom if field]
    projection = ','.join(main + ['subtasks'])
    metadata = {}
    def snapshot(source_key, supplied=None):
        def read():
            raw = supplied if supplied is not None else client.provider.get_json(
                '/rest/api/2/issue/' + quote(source_key, safe=''), params={'fields': projection})
            if not isinstance(raw, dict) or raw.get('key') != source_key:
                raise UpstreamUnavailable('복제할 원본 식별자를 확인할 수 없습니다.')
            return _node(client, raw, main, summary if source_key == key else None, metadata)
        result = client._mutation_receipts.execute(
            kind='issue-clone-source', mutation_id=_id(operation, source_key),
            payload={'source': source_key, 'actor': actor}, write=read,
            reconcile=lambda _receipt: Reconciliation(ABSENT), after_success=lambda _result: None,
            context={'actor': actor} if actor else None)
        # Bodies live only in individual durable receipts. No aggregate body copy is retained.
        result.pop('fields', None)
        return result
    root = snapshot(key)
    plan, seen, frontier = [root], {key}, [root]
    while include_children and frontier:
        expected, owners, following = [], {}, []
        def add(raw, owner, relation):
            source_key = raw.get('key')
            if source_key in seen:
                raise UpstreamUnavailable('복제할 티켓 계층이 중복되었습니다.')
            node = snapshot(source_key, raw)
            if node['parent'] != owner or node['relation'] != relation:
                raise UpstreamUnavailable('하위 티켓의 부모 연결이 변경되었습니다.')
            seen.add(source_key); following.append(node)
        for node in frontier:
            if node['epic']:
                for raw in _search(client, '"Epic Link" = ' + node['source'], projection):
                    if not (raw['fields']['issuetype'].get('subtask')):
                        add(raw, node['source'], client.s.epic_link_field_id)
            else:
                for child_key in node['children']:
                    if child_key in owners or not re.fullmatch(r'[A-Z][A-Z0-9_]*-\d+', child_key):
                        raise UpstreamUnavailable('Sub-task 식별자와 부모를 확인할 수 없습니다.')
                    owners[child_key] = node['source']; expected.append(child_key)
        for start in range(0, len(expected), 20):
            batch, returned = expected[start:start + 20], set()
            for raw in _search(client, 'key in (' + ','.join(expected[start:start + 20]) + ')', projection):
                if raw['key'] not in batch:
                    raise UpstreamUnavailable('조회 범위와 다른 하위 티켓이 반환되었습니다.')
                returned.add(raw['key']); add(raw, owners[raw['key']], 'parent')
            if returned != set(batch):
                raise UpstreamUnavailable('일부 하위 티켓을 확인하지 못했습니다. 아직 복제를 시작하지 않았습니다.')
        plan.extend(following); frontier = following
    return plan


def _node(client, row, main, summary, metadata):
    source = _source_fields(row)
    project = source['project']['key']
    scope = (project, source['issuetype']['name'])
    if scope not in metadata:
        metadata[scope] = client.create_fields(scope[1], strict=True, project_key=project)
    meta = metadata[scope]
    fields = {name: deepcopy(source[name]) for name in main if name in meta and name in source}
    fields.update(project={'key': project}, issuetype={'name': source['issuetype']['name']}, summary=summary or source['summary'])
    for name in ('priority', 'assignee'):
        if isinstance(fields.get(name), dict):
            value = fields[name]
            fields[name] = {'name': value['name']} if value.get('name') else {'id': value['id']}
    if fields.get('components'):
        fields['components'] = [{'name': value['name']} if value.get('name') else {'id': value['id']} for value in fields['components']]
    parent = (source.get('parent') or {}).get('key')
    relation = 'parent' if parent else client.s.epic_link_field_id
    parent = parent or source.get(client.s.epic_link_field_id) or ''
    if parent and relation not in meta:
        raise ValueError('원본의 부모·Epic 연결 항목을 생성 화면에서 사용할 수 없어 복제를 시작하지 않았습니다.')
    if relation == 'parent':
        fields['parent'] = {'key': parent}
    for name, definition in meta.items():
        if definition.get('required') and not definition.get('hasDefaultValue') and fields.get(name) in (None, '', []):
            raise ValueError('복제에 필요한 항목을 확인해 주세요: ' + str(definition.get('name') or name))
    children = source.get('subtasks')
    if not isinstance(children, list) or any(not isinstance(child, dict) or not child.get('key') for child in children):
        raise UpstreamUnavailable('Sub-task 목록이 불완전합니다.')
    return {'source': row['key'], 'fields': fields, 'parent': parent, 'relation': relation,
            'epic': source['issuetype']['name'].casefold() == 'epic', 'children': [child['key'] for child in children]}


def _source_fields(row):
    fields = row.get('fields') if isinstance(row, dict) else None
    if (not isinstance(fields, dict) or not (fields.get('project') or {}).get('key')
            or not (fields.get('issuetype') or {}).get('name') or not fields.get('summary')):
        raise UpstreamUnavailable('원본 티켓의 필수 정보가 불완전합니다.')
    return fields


def _search(client, jql, fields):
    start, total, keys, size = 0, None, set(), 20
    while True:
        try:
            data = client.provider.get_json('/rest/api/2/search', params={
                'jql': jql, 'fields': fields, 'startAt': start, 'maxResults': size})
        except UpstreamResponseTooLarge:
            if size == 1:
                raise
            size = max(1, size // 2); continue
        if not isinstance(data, dict):
            raise UpstreamUnavailable('복제 목록 응답이 불완전합니다.')
        batch, count = data.get('issues'), data.get('total')
        if (not isinstance(batch, list) or type(count) is not int or count < 0
                or data.get('startAt') != start or (total is not None and total != count)
                or len(batch) > size or start + len(batch) > count or (not batch and start < count)):
            raise UpstreamUnavailable('복제 목록이 변경되었거나 응답이 불완전합니다.')
        for row in batch:
            _source_fields(row)
            if not row.get('key') or row['key'] in keys:
                raise UpstreamUnavailable('복제 목록의 식별자가 불완전합니다.')
            keys.add(row['key']); yield row
        start += len(batch); total = count
        if start >= total:
            return
