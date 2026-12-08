"""Bulk metadata updates commit a group of rows in one Table transaction (one source write, one index-coverage
reservation) instead of one tracked write per photo, and fall back to the per-row path when a group keeps losing."""
from azure.core.exceptions import ResourceModifiedError

import app
from tests.fakes import FakeTable

USER = 'u1'


def _world(monkeypatch, names=('a.jpg', 'b.jpg', 'c.jpg'), **extra_rows):
    table = FakeTable()
    for name in names:
        table.upsert_entity({'PartitionKey': USER, 'RowKey': name, 'rating': 0, **extra_rows.get(name, {})})
    monkeypatch.setattr(app, 'metadata_table_client', table)
    monkeypatch.setattr(app, '_photo_processing_complete', lambda entity: False)
    monkeypatch.setattr(app, '_invalidate_metadata_scan_cache', lambda uid: None)
    monkeypatch.setattr(app, 'metadata_updates_affect_search_indexes', lambda updates: False)
    monkeypatch.setattr(app, 'metadata_updates_affect_sort_index', lambda updates: False)
    return table


def test_a_group_commits_in_one_transaction(monkeypatch):
    table = _world(monkeypatch)
    outcomes = app._update_metadata_entities_batch(USER, ['a.jpg', 'b.jpg', 'c.jpg'], {'rating': 4})
    assert outcomes == {'a.jpg': 'saved', 'b.jpg': 'saved', 'c.jpg': 'saved'}
    assert len(table.submit_transaction_calls) == 1 and len(table.submit_transaction_calls[0]) == 3
    assert {table.rows[(USER, n)]['rating'] for n in ('a.jpg', 'b.jpg', 'c.jpg')} == {4}
    assert all(table.rows[(USER, n)]['last_processing_update'] for n in ('a.jpg', 'b.jpg', 'c.jpg'))


def test_groups_are_capped_at_the_table_transaction_limit(monkeypatch):
    names = [f'p{i}.jpg' for i in range(app.SOFT_DELETE_TRANSACTION_SIZE + 5)]
    table = _world(monkeypatch, names=names)
    outcomes = app._update_metadata_entities_batch(USER, names, {'rating': 2})
    assert set(outcomes.values()) == {'saved'}
    assert [len(call) for call in table.submit_transaction_calls] == [app.SOFT_DELETE_TRANSACTION_SIZE, 5]


def test_missing_and_deleted_rows_are_reported_without_blocking_the_rest(monkeypatch):
    table = _world(monkeypatch, names=('a.jpg', 'gone.jpg'), **{'gone.jpg': {'processing_state': 'deleted'}})
    outcomes = app._update_metadata_entities_batch(USER, ['a.jpg', 'gone.jpg', 'never.jpg'], {'rating': 5})
    assert outcomes == {'a.jpg': 'saved', 'gone.jpg': 'error', 'never.jpg': 'not_found'}
    assert table.rows[(USER, 'a.jpg')]['rating'] == 5 and table.rows[(USER, 'gone.jpg')]['rating'] == 0


def test_a_lost_race_rereads_and_retries_the_whole_group(monkeypatch):
    table = _world(monkeypatch)
    real = table.submit_transaction
    state = {'calls': 0}

    def flaky(operations):
        state['calls'] += 1
        if state['calls'] == 1:
            raise ResourceModifiedError('changed')
        return real(operations)

    monkeypatch.setattr(table, 'submit_transaction', flaky)
    outcomes = app._update_metadata_entities_batch(USER, ['a.jpg', 'b.jpg'], {'rating': 3})
    assert outcomes == {'a.jpg': 'saved', 'b.jpg': 'saved'} and state['calls'] == 2
    assert table.rows[(USER, 'a.jpg')]['rating'] == 3


def test_a_group_that_keeps_losing_falls_back_to_row_by_row(monkeypatch):
    table = _world(monkeypatch)
    monkeypatch.setattr(table, 'submit_transaction', lambda operations: (_ for _ in ()).throw(ResourceModifiedError('changed')))
    singles = []
    monkeypatch.setattr(app, '_update_metadata_entity_fields',
                        lambda uid, name, fields: singles.append((name, fields)) or fields)
    outcomes = app._update_metadata_entities_batch(USER, ['a.jpg', 'b.jpg'], {'rating': 1})
    assert outcomes == {'a.jpg': 'saved', 'b.jpg': 'saved'}
    assert sorted(singles) == [('a.jpg', {'rating': 1}), ('b.jpg', {'rating': 1})]


def test_rows_already_holding_the_values_use_the_per_row_path(monkeypatch):
    table = _world(monkeypatch, **{'a.jpg': {'rating': 4}})
    singles = []
    monkeypatch.setattr(app, '_update_metadata_entity_fields',
                        lambda uid, name, fields: singles.append(name) or fields)
    outcomes = app._update_metadata_entities_batch(USER, ['a.jpg', 'b.jpg'], {'rating': 4})
    assert outcomes == {'a.jpg': 'saved', 'b.jpg': 'saved'} and singles == ['a.jpg']
    assert len(table.submit_transaction_calls) == 1 and len(table.submit_transaction_calls[0]) == 1


def test_published_index_intents_follow_a_durable_commit(monkeypatch):
    _world(monkeypatch)
    published = []
    monkeypatch.setattr(app.storage_utils_module, 'DURABLE_INDEX_UPDATES', True)
    monkeypatch.setattr(app.storage_utils_module, 'prepare_metadata_index_intent',
                        lambda entity, changed, **_: entity.__setitem__('indexPending', '{"kinds": ["sort"]}'))
    monkeypatch.setattr(app.storage_utils_module, 'publish_metadata_index_intent',
                        lambda uid, name, entity: published.append((name, entity.get('indexPending'))))
    app._update_metadata_entities_batch(USER, ['a.jpg', 'b.jpg'], {'rating': 2})
    assert sorted(published) == [('a.jpg', '{"kinds": ["sort"]}'), ('b.jpg', '{"kinds": ["sort"]}')]


def test_each_row_can_carry_its_own_fields_in_the_same_transaction(monkeypatch):
    table = _world(monkeypatch)
    per_name = {'a.jpg': {'faceCount': 1}, 'b.jpg': {'faceCount': 2}, 'c.jpg': {'faceCount': 3}}
    outcomes = app._update_metadata_entities_batch(USER, list(per_name), {}, per_name_updates=per_name)
    assert set(outcomes.values()) == {'saved'}
    assert len(table.submit_transaction_calls) == 1
    assert [table.rows[(USER, n)]['faceCount'] for n in ('a.jpg', 'b.jpg', 'c.jpg')] == [1, 2, 3]
