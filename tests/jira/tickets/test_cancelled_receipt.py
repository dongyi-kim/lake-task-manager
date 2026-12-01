"""Disconnecting a later queued subrequest never erases a compound receipt."""
import pytest

from app.auth.base import MutationOutcomeUnknown, RequestCancelled
from app.infra.cache import Cache
from app.jira.mutation_recovery import MutationReceiptStore, Reconciliation, FOUND


def test_cancelled_later_step_retains_receipt_and_reconciles_without_duplicate_write():
    cache = Cache(':memory:')
    try:
        receipts = MutationReceiptStore(cache, 'test')
        commits = []
        def write():
            commits.append('Jira-object-1')
            raise RequestCancelled('later step left before dispatch')
        args = dict(kind='compound', mutation_id='cancel:compound:0001', payload={'key':'P-1'},
            write=write, reconcile=lambda _: Reconciliation(FOUND, {'id':'Jira-object-1'}),
            after_success=lambda _: None)
        with pytest.raises(MutationOutcomeUnknown):
            receipts.execute(**args)
        assert receipts.receipt('compound', args['mutation_id'])['state'] == 'pending'
        assert receipts.execute(**args) == {'id':'Jira-object-1'}
        assert commits == ['Jira-object-1']
    finally:
        cache.close()
