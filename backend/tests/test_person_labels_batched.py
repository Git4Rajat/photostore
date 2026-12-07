"""Labelling a group (many overflow shards) and group merges save names in transactions, not row by row."""
import app
from routes import people
from tests.fakes import FakeTable

USER = 'u1'


def _world(monkeypatch, count=250):
    persons = FakeTable()
    for n in range(count):
        persons.upsert_entity({'PartitionKey': USER, 'RowKey': f'p{n}', 'name': 'Old'})
    monkeypatch.setattr(app, 'person_table_client', persons)
    monkeypatch.setattr(app, 'blob_service_client', None)
    monkeypatch.setattr(app, '_invalidate_people_scan_cache', lambda uid: None)
    return persons


def test_many_rows_commit_in_transactions_of_one_hundred(monkeypatch):
    persons = _world(monkeypatch)
    saved = people._save_person_labels(USER, [f'p{n}' for n in range(250)], 'Mum')
    assert len(saved) == 250
    assert [len(c) for c in persons.submit_transaction_calls] == [100, 100, 50]
    assert all(row['name'] == 'Mum' and row['labelPending'] for row in persons.rows.values())
    assert len({row['labelPending'] for row in persons.rows.values()}) == 250


def test_rows_already_holding_the_name_are_skipped_and_missing_rows_reported(monkeypatch):
    persons = _world(monkeypatch, count=3)
    persons.rows[(USER, 'p0')]['name'] = 'Mum'
    saved = people._save_person_labels(USER, ['p0', 'p1', 'gone'], 'Mum')
    assert saved['gone'] is None and saved['p0']['name'] == 'Mum' and saved['p1']['name'] == 'Mum'
    assert [len(c) for c in persons.submit_transaction_calls] == [1]


def test_a_lost_race_falls_back_to_row_by_row(monkeypatch):
    persons = _world(monkeypatch, count=5)
    monkeypatch.setattr(persons, 'submit_transaction', lambda ops: (_ for _ in ()).throw(RuntimeError('race')))
    saved = people._save_person_labels(USER, [f'p{n}' for n in range(5)], 'Mum')
    assert all(row['name'] == 'Mum' for row in saved.values())
    assert all(row['name'] == 'Mum' for row in persons.rows.values())


def test_intents_publish_once_for_the_whole_group(monkeypatch):
    dirty = FakeTable()
    calls = []
    monkeypatch.setattr(app, 'people_dirty_set_table_client', dirty)
    monkeypatch.setattr(app, 'mark_people_dirty', lambda uid, ids: calls.append(('dirty', list(ids))))
    monkeypatch.setattr(app, 'dispatch_scoped_rebuild', lambda *a, **k: calls.append(('dispatch',)) or 'queued')
    rows = {f'p{n}': {'labelPending': f't{n}'} for n in range(150)}
    assert app.publish_person_label_intents(USER, rows) is True
    assert [len(c) for c in dirty.submit_transaction_calls] == [100, 50]
    assert [c[0] for c in calls] == ['dirty', 'dispatch']


def test_a_name_that_flips_named_state_drops_a_merges_narrow_hint(monkeypatch):
    persons = _world(monkeypatch, count=3)
    for n in range(3):
        persons.rows[(USER, f'p{n}')].update(name='', labelMembershipPending=True, labelRewriteFaceIds='["f1"]')
    people._save_person_labels(USER, ['p0', 'p1'], 'Mum')
    assert persons.rows[(USER, 'p0')]['labelRewriteFaceIds'] == ''
    people._save_person_label(USER, 'p2', 'Dad')
    assert persons.rows[(USER, 'p2')]['labelRewriteFaceIds'] == ''
