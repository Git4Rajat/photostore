"""Which face/person writes publish a library source revision (docs/audits/carry-forward-mutation-audit-2026-12-04.md).

Characterization of today's behaviour, not a statement of what it should be. The carry-forward wave
baseline is valid only while the revision token is unchanged, so every row marked `2` below
invalidates it. If the vision batch path is later exempted (audit finding A1), change that row.
"""
import pytest

import app
import clustering_lease


class _Table:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


@pytest.fixture
def client(monkeypatch):
    publishes = []
    monkeypatch.setattr(clustering_lease, 'mark_library_changed', lambda *args: publishes.append(args[2]))
    monkeypatch.setattr(app, 'PEOPLE_ASSIGNMENT_ENGINE', 'faiss')
    monkeypatch.setattr(app, 'blob_service_client', object())
    wrapped = app._InvalidatingTableClient(_Table(), lambda partition: None)
    monkeypatch.setattr(app, 'face_table_client', wrapped)
    return wrapped, publishes


UNOWNED = {'PartitionKey': 'lib', 'RowKey': 'f1', 'filename': 'a.jpg'}
ASSIGNED = {'PartitionKey': 'lib', 'RowKey': 'f2', 'personId': 'p1'}


@pytest.mark.parametrize('call, expected', [
    (lambda c: c.upsert_entity(dict(UNOWNED)), 0),
    (lambda c: c.create_entity(dict(UNOWNED)), 0),
    # The vision worker's conditional face writes: updates and batched transactions of unowned faces.
    (lambda c: c.update_entity(dict(UNOWNED), etag='x'), 2),
    (lambda c: c.submit_transaction([('create', dict(UNOWNED))]), 2),
    (lambda c: c.submit_transaction([('update', dict(UNOWNED), {})]), 2),
    (lambda c: c.upsert_entity(dict(ASSIGNED)), 2),
    (lambda c: c.delete_entity(partition_key='lib', row_key='f1'), 2),
])
def test_publishes_before_and_after_every_write_except_unowned_upsert_and_create(client, call, expected):
    wrapped, publishes = client
    call(wrapped)
    assert publishes == ['lib'] * expected
