"""Clones retain hierarchy and safely resume an immutable operation."""
from copy import deepcopy
import json
import re

import pytest

from app.auth.base import UpstreamUnavailable
from app.jira.mutation_recovery import MutationReceiptStore


def clone_client(factory):
    rows = {
        'DL-1': {'project': {'key': 'DL'}, 'issuetype': {'name': 'Task', 'subtask': False},
                 'summary': 'original', 'description': 'full source body', 'priority': {'name': 'High'},
                 'assignee': {'name': 'owner'}, 'labels': ['label'], 'components': [{'name': 'ETL'}],
                 'subtasks': [{'key': 'DL-2'}]},
        'DL-2': {'project': {'key': 'DL'}, 'issuetype': {'name': 'Sub-task', 'subtask': True},
                 'summary': 'child', 'description': 'child body', 'parent': {'key': 'DL-1'}, 'subtasks': []},
    }
    reads, writes, failing = [], [], [False]
    def get(path, params=None):
        reads.append((path, params))
        if path == '/rest/api/2/search':
            if failing[0]:
                raise UpstreamUnavailable('source unavailable')
            keys = [key for key in rows if key in re.findall(r'DL-\d+', params['jql'])]
            start, size = params.get('startAt', 0), params.get('maxResults', 20)
            return {'startAt': start, 'total': len(keys), 'issues': [dict(key=key, fields=deepcopy(rows[key])) for key in keys[start:start + size]]}
        return {'key': path.rsplit('/', 1)[-1], 'fields': deepcopy(rows[path.rsplit('/', 1)[-1]])}
    client = factory(get)
    client._mutation_receipts = MutationReceiptStore(client.cache, client.env, scope=client.mutation_scope())
    client.create_fields = lambda *_args, **_kwargs: {key: {'required': key in ('summary', 'issuetype')}
        for key in ('summary', 'issuetype', 'description', 'priority', 'assignee', 'labels', 'components', 'parent')}
    client.mutation_actor_identity = lambda: {'id': 'tester', 'aliases': ['tester']}
    client.assert_mutation_actor_identity = lambda _actor: True
    def create(fields, *, parent_key=None, mutation_id=None, **_kwargs):
        prior = next((row for row in writes if row['id'] == mutation_id), None)
        if prior:
            assert prior['fields'] == fields
            return {'key': prior['key']}
        if failing[0]:
            raise UpstreamUnavailable('create unavailable')
        row = {'key': 'DL-' + str(100 + len(writes)), 'id': mutation_id, 'fields': deepcopy(fields)}
        writes.append(row)
        if len(writes) == 1:
            failing[0] = True
        return {'key': row['key']}
    client._create_issue_fields = create
    return client, rows, reads, writes, failing


def test_clone_with_children_resumes_without_recopied_or_duplicated_root(jira_client_factory):
    client, rows, reads, writes, failing = clone_client(jira_client_factory)
    with pytest.raises(UpstreamUnavailable):
        client.clone_ticket('DL-1', 'copy', True, 'clone-operation')
    assert len(writes) == 1
    rows['DL-1']['description'] = 'changed later'
    rows['DL-1']['subtasks'] = []
    failing[0] = False
    result = client.clone_ticket('DL-1', 'copy', True, 'clone-operation')
    assert result['key'] == 'DL-100' and len(result['created']) == 2
    assert len(writes) == 2 and writes[0]['fields']['description'] == 'full source body'
    assert writes[1]['fields']['parent'] == {'key': 'DL-100'}
    assert writes[0]['fields']['summary'] == 'copy'
    assert writes[0]['fields']['priority'] == {'name': 'High'}
    assert not {'status', 'resolution', 'reporter', 'comment', 'worklog', 'attachment'} & writes[0]['fields'].keys()


def test_single_clone_does_not_query_or_create_descendants(jira_client_factory):
    client, _rows, reads, writes, _failing = clone_client(jira_client_factory)
    result = client.clone_ticket('DL-1', 'copy only', False, 'single-operation')
    assert len(result['created']) == len(writes) == 1
    assert len(reads) == 1


def test_incomplete_descendant_read_never_creates_a_partial_family(jira_client_factory):
    client, _rows, _reads, writes, failing = clone_client(jira_client_factory)
    failing[0] = True
    with pytest.raises(UpstreamUnavailable):
        client.clone_ticket('DL-1', 'copy', True, 'unavailable-operation')
    assert writes == []


def test_mismatched_child_parent_never_creates_a_partial_family(jira_client_factory):
    client, rows, _reads, writes, _failing = clone_client(jira_client_factory)
    rows['DL-2']['parent'] = {'key': 'DL-99'}
    with pytest.raises(UpstreamUnavailable):
        client.clone_ticket('DL-1', 'copy', True, 'wrong-parent-operation')
    assert writes == []


def test_native_mock_clone_and_delete_preserve_complete_relationships(jira_client_factory):
    from app.auth.base import UpstreamError
    from app.auth.inprocess import InProcessProvider
    client = jira_client_factory(lambda *_args, **_kwargs: {})
    client._provider = InProcessProvider()
    client._mutation_receipts = MutationReceiptStore(client.cache, client.env, scope=client.mutation_scope())
    root = client.create_child(None, 'Task', 'clone integration root', priority='High', description='h2. Full source')['key']
    kind = client.child_types(root)[0]
    client.create_child(root, kind, 'clone integration child', parent_is_epic=False)
    result = client.clone_ticket(root, 'new copied root', True, 'native-clone-operation')
    copied = client.provider.get_json('/rest/api/2/issue/' + result['key'])
    assert len(result['created']) == 2 and len(copied['fields']['subtasks']) == 1
    assert copied['fields']['description'] == 'h2. Full source'
    assert copied['fields']['priority']['name'] == 'High'
    assert client.clone_ticket(root, 'new copied root', True, 'native-clone-operation') == result
    with pytest.raises(UpstreamError) as blocked:
        client.delete_issue(result['key'])
    assert blocked.value.status == 400
    child_key = result['created'][1]['key']
    client.get_issue(child_key)
    deleted = client.delete_issue(result['key'], delete_subtasks=True)
    assert deleted['ok'] and deleted['deletedKeys'] == [result['key'], child_key]
    assert client.cache.metadata('issue:' + client.env + ':' + child_key) is None
    assert client.provider._client.get('/rest/api/2/issue/' + result['key']).status_code == 404
    assert client.provider._client.get('/rest/api/2/issue/' + child_key).status_code == 404


def test_native_mock_epic_clone_remaps_tasks_and_subtasks(jira_client_factory):
    from app.auth.inprocess import InProcessProvider
    client = jira_client_factory(lambda *_args, **_kwargs: {})
    client._provider = InProcessProvider()
    client._mutation_receipts = MutationReceiptStore(client.cache, client.env, scope=client.mutation_scope())
    epic = client.create_epic('clone integration epic')['key']
    task = client.create_child(epic, 'Task', 'epic task', parent_is_epic=True)['key']
    client.create_child(task, client.child_types(task)[0], 'epic subtask', parent_is_epic=False)
    result = client.clone_ticket(epic, 'copied epic', True, 'native-epic-operation')
    assert len(result['created']) == 3
    mapping = {row['sourceKey']: row['key'] for row in result['created']}
    copied_task = client.provider.get_json('/rest/api/2/issue/' + mapping[task])['fields']
    assert copied_task[client.s.epic_link_field_id] == mapping[epic]
    copied_subtask = client.provider.get_json('/rest/api/2/issue/' + result['created'][2]['key'])['fields']
    assert copied_subtask['parent']['key'] == mapping[task]


def test_definite_child_rejection_preserves_committed_progress(jira_client_factory):
    from app.auth.base import UpstreamError
    from app.jira.issue_clone import ClonePartialFailure
    client, _rows, _reads, writes, failing = clone_client(jira_client_factory)
    create = client._create_issue_fields
    def reject_child(*args, **kwargs):
        try:
            return create(*args, **kwargs)
        except UpstreamUnavailable:
            raise UpstreamError(403, '/issue', 'child permission denied')
    client._create_issue_fields = reject_child
    with pytest.raises(ClonePartialFailure) as partial:
        client.clone_ticket('DL-1', 'copy', True, 'partial-forbidden-operation')
    assert partial.value.uncertain and partial.value.status == 403
    assert partial.value.created == [{'sourceKey': 'DL-1', 'key': 'DL-100'}]
    failing[0] = False
    result = client.clone_ticket('DL-1', 'copy', True, 'partial-forbidden-operation')
    assert result['key'] == 'DL-100' and len(writes) == 2


def test_unavailable_epic_relation_is_rejected_before_any_creation(jira_client_factory):
    client, rows, _reads, writes, _failing = clone_client(jira_client_factory)
    rows['DL-1'][client.s.epic_link_field_id] = 'DL-99'
    with pytest.raises(ValueError):
        client.clone_ticket('DL-1', 'copy', False, 'missing-epic-field-operation')
    assert writes == []


def test_explicitly_unassigned_source_is_preserved(jira_client_factory):
    client, rows, _reads, writes, _failing = clone_client(jira_client_factory)
    rows['DL-1']['assignee'] = None
    client.clone_ticket('DL-1', 'copy', False, 'unassigned-operation')
    assert 'assignee' in writes[0]['fields'] and writes[0]['fields']['assignee'] is None


def test_multi_page_family_manifest_never_collects_full_bodies(jira_client_factory):
    client, rows, reads, _writes, _failing = clone_client(jira_client_factory)
    metadata_reads, metadata = [], client.create_fields
    def read_metadata(kind, **kwargs):
        metadata_reads.append(kind)
        return metadata(kind, **kwargs)
    client.create_fields = read_metadata
    rows['DL-1']['subtasks'] = []
    for index in range(2, 44):
        key = 'DL-' + str(index)
        rows['DL-1']['subtasks'].append({'key': key})
        rows[key] = dict(rows['DL-2'], description='large source body ' * 20000,
                        parent={'key': 'DL-1'}, subtasks=[])
    with pytest.raises(UpstreamUnavailable):
        client.clone_ticket('DL-1', 'copy', True, 'large-family-operation')
    receipt = client._mutation_receipts.receipt('issue-clone-plan', 'large-family-operation')
    encoded = json.dumps(receipt['result'])
    assert len(encoded) < 30000
    has_body = 'large source body' in encoded
    assert has_body is False
    assert len(receipt['result']) == 43
    assert len([path for path, _params in reads if path == '/rest/api/2/search']) == 3
    assert sorted(metadata_reads) == ['Sub-task', 'Task']


def test_oversized_source_pages_shrink_before_resuming_the_clone(jira_client_factory):
    from app.auth.base import UpstreamResponseTooLarge
    client, _rows, _reads, writes, _failing = clone_client(jira_client_factory)
    read, sizes = client.provider.get_json, []
    def bounded(path, params=None):
        if path == '/rest/api/2/search':
            sizes.append(params['maxResults'])
            if params['maxResults'] > 1:
                raise UpstreamResponseTooLarge('source page too large')
        return read(path, params)
    client.provider.get_json = bounded
    with pytest.raises(UpstreamUnavailable):
        client.clone_ticket('DL-1', 'copy', True, 'oversized-page-operation')
    assert sizes[0] == 20 and sizes[-1] == 1 and len(writes) == 1
    assert all(left > right for left, right in zip(sizes, sizes[1:]))


@pytest.mark.parametrize('status', [401, 403])
def test_partial_clone_http_keeps_authentication_and_permission_distinct(status):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.auth.base import UpstreamError
    from app.jira.issue_clone import ClonePartialFailure
    from app.routes.ticket_commands import build_ticket_command_router
    created = [{'sourceKey': 'DL-1', 'key': 'DL-100'}]
    def clone(*_args):
        raise ClonePartialFailure(UpstreamError(status, '/issue', 'child rejected'), created, 2)
    app = FastAPI()
    app.include_router(build_ticket_command_router(get_client=lambda: SimpleNamespace(clone_ticket=clone),
        settings=None, may_edit=lambda _key: True, require_edit=lambda _key: None, session_user=lambda: {}))
    response = TestClient(app).post('/api/ticket/DL-1/clone', json={
        'summary': 'copy', 'includeChildren': True, 'clientMutationId': 'partial-http-operation'})
    assert response.status_code == status
    assert response.json()['uncertain'] and response.json()['created'] == created
    assert response.json()['needLogin'] is (status == 401)
