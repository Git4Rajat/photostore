"""Restoring trashed photos commits a group of rows in one Table transaction and removes their trash-index
entries once, instead of one tracked write and one index delete per photo."""
import json

import app
from tests.fakes import FakeTable

USER = 'u1'
FIELD = app.BROWSER_PROCESSING_STATUS_FIELDS[0][0]


def _world(monkeypatch, names, live=()):
    table = FakeTable()
    for name in names:
        state = 'active' if name in live else 'deleted'
        table.upsert_entity({
            'PartitionKey': USER, 'RowKey': name, 'processing_state': state,
            'deletedAt': '' if name in live else '2026-12-01T00:00:00+00:00',
            'preDeleteStatuses': json.dumps({FIELD: 'complete'}),
            FIELD: 'deleted',
        })
    removed = []
    monkeypatch.setattr(app, 'metadata_table_client', table)
    monkeypatch.setattr(app, '_trash_index_remove', lambda uid, names: removed.append(list(names)))
    return table, removed


def test_a_group_restores_in_one_transaction_and_one_index_delete(monkeypatch):
    table, removed = _world(monkeypatch, ['a.jpg', 'b.jpg', 'c.jpg'])
    outcomes = app._restore_deleted_rows(USER, ['a.jpg', 'b.jpg', 'c.jpg'])
    assert set(outcomes.values()) == {'restored'}
    assert len(table.submit_transaction_calls) == 1 and len(table.submit_transaction_calls[0]) == 3
    row = table.rows[(USER, 'a.jpg')]
    assert row['processing_state'] == 'active' and row['deletedAt'] == '' and row[FIELD] == 'complete'
    assert removed == [['a.jpg', 'b.jpg', 'c.jpg']]


def test_groups_are_capped_at_the_transaction_limit(monkeypatch):
    names = [f'p{i}.jpg' for i in range(app.SOFT_DELETE_TRANSACTION_SIZE + 3)]
    table, removed = _world(monkeypatch, names)
    assert set(app._restore_deleted_rows(USER, names).values()) == {'restored'}
    assert [len(call) for call in table.submit_transaction_calls] == [app.SOFT_DELETE_TRANSACTION_SIZE, 3]
    assert [len(group) for group in removed] == [app.SOFT_DELETE_TRANSACTION_SIZE, 3]


def test_missing_and_already_live_rows_do_not_block_the_rest(monkeypatch):
    table, removed = _world(monkeypatch, ['a.jpg', 'live.jpg'], live=('live.jpg',))
    outcomes = app._restore_deleted_rows(USER, ['a.jpg', 'live.jpg', 'never.jpg'])
    assert outcomes == {'a.jpg': 'restored', 'live.jpg': 'restored', 'never.jpg': 'not_found'}
    assert sorted(removed[0]) == ['a.jpg', 'live.jpg']


def test_a_refused_transaction_falls_back_to_row_by_row(monkeypatch):
    table, removed = _world(monkeypatch, ['a.jpg', 'b.jpg'])
    monkeypatch.setattr(table, 'submit_transaction', lambda operations: (_ for _ in ()).throw(RuntimeError('refused')))
    outcomes = app._restore_deleted_rows(USER, ['a.jpg', 'b.jpg'])
    assert outcomes == {'a.jpg': 'restored', 'b.jpg': 'restored'}
    assert table.rows[(USER, 'b.jpg')]['processing_state'] == 'active'
