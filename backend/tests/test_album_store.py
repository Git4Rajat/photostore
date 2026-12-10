"""Albums are not limited to one 64 KB table property any more."""
import json

import pytest

import album_store
import app
from routes import albums
from tests.fakes import FakeTable


def test_round_trip_across_many_properties_and_back_to_one():
    entity = {'filenames': '[]'}
    names = [f'IMG_{i:08d}.jpg' for i in range(10000)]
    album_store.write_filenames(entity, names)
    chunk_props = [k for k in entity if k.startswith('filenames')]
    assert len(chunk_props) > 3 and all(len(entity[k].encode('utf-16-le')) <= 65536 for k in chunk_props)
    assert album_store.read_filenames(entity) == names
    album_store.write_filenames(entity, names[:3])                        # shrinking clears the chunks it no longer uses
    assert album_store.read_filenames(entity) == names[:3]
    assert all(entity[k] == '' for k in chunk_props if k != 'filenames')


def test_rows_written_before_this_change_still_read():
    assert album_store.read_filenames({'filenames': json.dumps(['a.jpg', 'b.jpg'])}) == ['a.jpg', 'b.jpg']
    assert album_store.read_filenames({}) == [] and album_store.read_filenames({'filenames': 'not json'}) == []


def test_unicode_names_never_overflow_a_property():
    names = [f'📷{i}-é.jpg' for i in range(20000)]
    entity = {}
    kept, cut = album_store.fit(names)
    album_store.write_filenames(entity, kept)
    assert all(len(v.encode('utf-16-le')) <= 65536 for k, v in entity.items())
    assert album_store.read_filenames(entity) == kept and (cut or len(kept) == len(names))


def test_too_large_raises_and_fit_returns_the_longest_prefix():
    names = [f'a-fairly-long-original-photo-name-{i:07d}.jpg' for i in range(40000)]
    with pytest.raises(album_store.AlbumTooLarge):
        album_store.write_filenames({}, names)
    kept, cut = album_store.fit(names)
    assert cut and 5000 < len(kept) < 40000 and kept == names[:len(kept)]
    album_store.write_filenames({}, kept)                                  # it really fits


def test_adding_beyond_capacity_is_a_clear_413_not_a_500(monkeypatch):
    table, meta = FakeTable(), FakeTable()
    names = [f'a-fairly-long-original-photo-name-{i:07d}.jpg' for i in range(40000)]
    for n in names[-50:]:
        meta.upsert_entity({'PartitionKey': 'u1', 'RowKey': n})
    monkeypatch.setattr(app, 'metadata_table_client', meta)
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_albums_table_available', lambda: True)
    entity = {'PartitionKey': 'u1', 'RowKey': 'al', 'filenames': '[]'}
    album_store.write_filenames(entity, album_store.fit(names)[0])         # already at capacity
    monkeypatch.setattr(app, '_load_album_entity', lambda uid, aid, **kwargs: entity)
    monkeypatch.setattr(app, '_save_album_entity', lambda e: table.upsert_entity(e))
    with app.app.test_request_context('/api/albums/al/photos/add', method='POST', json={'filenames': names[-50:]}):
        response = albums.add_photos_to_album('al')
    assert response[1] == 413 and response[0].get_json()['code'] == 'album_too_large'


def test_smart_album_larger_than_capacity_is_trimmed_with_a_message(monkeypatch):
    saved = []
    names = [f'a-fairly-long-original-photo-name-{i:07d}.jpg' for i in range(40000)]
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_albums_table_available', lambda: True)
    monkeypatch.setattr(app, 'albums_table_client', type('T', (), {'query_entities': lambda self, q: []})())
    monkeypatch.setattr(app, '_save_album_entity', lambda e: saved.append(e))
    monkeypatch.setattr(app, '_smart_album_candidates', lambda uid, rule, rows: [{'name': 'Uploaded: Jan 1', 'filenames': names}])
    import search_db
    monkeypatch.setattr(search_db, 'open_database', lambda uid, **k: None)
    monkeypatch.setattr(app, '_iter_metadata_rows_for_user', lambda *a, **k: iter([]))
    with app.app.test_request_context('/api/albums/autocreate', method='POST', json={'rule': 'recent-upload'}):
        payload = albums.create_smart_album_now('u1', 'recent-upload')[0]
    assert payload['count'] == 1 and 'larger than one album can hold' in payload['message']
    assert 0 < payload['album']['photoCount'] < 40000
    assert len(album_store.read_filenames(saved[0])) == payload['album']['photoCount']


def test_smart_album_reports_its_photo_count_separately_from_the_albums_made(monkeypatch):
    names = [f'p{i:03d}.jpg' for i in range(75)]
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_albums_table_available', lambda: True)
    monkeypatch.setattr(app, 'albums_table_client', type('T', (), {'query_entities': lambda self, q: []})())
    monkeypatch.setattr(app, '_save_album_entity', lambda e: None)
    monkeypatch.setattr(app, '_smart_album_candidates', lambda uid, rule, rows: [{'name': 'Tag/Object: Comic', 'filenames': names}])
    import search_db
    monkeypatch.setattr(search_db, 'open_database', lambda uid, **k: None)
    monkeypatch.setattr(app, '_iter_metadata_rows_for_user', lambda *a, **k: iter([]))
    with app.app.test_request_context('/api/albums/autocreate', method='POST', json={'rule': 'recent-upload'}):
        payload = albums.create_smart_album_now('u1', 'recent-upload')[0]
    assert payload['count'] == 1            # albums created
    assert payload['photoCount'] == 75      # what the toast should say


def _album_world(monkeypatch, count=50):
    meta = FakeTable()
    names = [f'p{i:03d}.jpg' for i in range(count)]
    for n in names:
        meta.upsert_entity({'PartitionKey': 'u1', 'RowKey': n, 'processing_state': 'deleted' if n == 'p003.jpg' else 'active'})
    entity = {'PartitionKey': 'u1', 'RowKey': 'al', 'name': 'Trip'}
    album_store.write_filenames(entity, names)
    monkeypatch.setattr(app, 'metadata_table_client', meta)
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_albums_table_available', lambda: True)
    monkeypatch.setattr(app, '_load_album_entity', lambda uid, aid, **kwargs: entity)
    monkeypatch.setattr(app, '_album_cover_thumbnail_url', lambda uid, names, entity=None: '')
    monkeypatch.setattr(app, '_load_people_name_index', lambda uid: ({}, {}))
    monkeypatch.setattr(app, '_build_photo_summaries_page', lambda uid, items, pn: [{'filename': n} for n, _ in items])
    return meta, names


def test_album_detail_pages_in_album_order_and_skips_trashed(monkeypatch):
    _album_world(monkeypatch)
    with app.app.test_request_context('/api/albums/al?offset=0&limit=10'):
        page1 = albums.get_album('al').get_json()
    assert [p['filename'] for p in page1['photos']] == [f'p{i:03d}.jpg' for i in range(10) if i != 3]
    assert page1['total'] == 50 and page1['hasMore'] is True
    with app.app.test_request_context('/api/albums/al?offset=40&limit=10'):
        last = albums.get_album('al').get_json()
    assert len(last['photos']) == 10 and last['hasMore'] is False
    with app.app.test_request_context('/api/albums/al'):
        everything = albums.get_album('al').get_json()
    assert len(everything['photos']) == 49 and 'hasMore' not in everything


def test_album_photos_are_read_in_batches_not_one_by_one(monkeypatch):
    meta, names = _album_world(monkeypatch, count=45)
    queries, points = [], []
    real_q, real_g = meta.query_entities, meta.get_entity
    meta.query_entities = lambda f, **k: (queries.append(f), real_q(f, **k))[1]
    meta.get_entity = lambda partition_key, row_key: (points.append(row_key), real_g(partition_key, row_key))[1]
    with app.app.test_request_context('/api/albums/al'):
        albums.get_album('al')
    assert len(queries) == 3 and not points                                  # ceil(45 / 15) round trips


# --- membership table for albums that outgrow one row --------------------------------------------

class _SortedTable(FakeTable):
    def query_entities(self, filter_str, select=None, **kw):
        return sorted(super().query_entities(filter_str, select=select, **kw), key=lambda r: r['RowKey'])


@pytest.fixture
def members(monkeypatch):
    table = _SortedTable()
    monkeypatch.setattr(album_store, '_MEMBERS', table)
    return table


BIG = [f'a-fairly-long-original-photo-name-{i:07d}.jpg' for i in range(40000)]


def test_oversized_album_is_promoted_and_pages(members):
    entity = {'PartitionKey': 'u', 'RowKey': 'alb'}
    album_store.set_all(entity, BIG)
    assert album_store.is_table_backed(entity) and album_store.count(entity) == 40000
    assert album_store.read_filenames(entity) == [] and len(members.rows) == 40000
    names, total = album_store.page(entity, 39990, 50)
    assert total == 40000 and names == BIG[39990:]
    assert album_store.contains(entity, BIG[5]) and not album_store.contains(entity, 'nope.jpg')


def test_table_backed_add_and_remove_count_only_real_changes(members):
    entity = {'PartitionKey': 'u', 'RowKey': 'alb'}
    album_store.set_all(entity, BIG)
    assert album_store.add(entity, [BIG[0], 'new-1.jpg', 'new-1.jpg', 'new-2.jpg']) == ['new-1.jpg', 'new-2.jpg']
    assert album_store.count(entity) == 40002
    assert album_store.remove(entity, ['new-1.jpg', 'missing.jpg']) == ['new-1.jpg']
    assert album_store.count(entity) == 40001
    album_store.delete_members(entity)
    assert not members.rows


def test_small_album_growing_past_the_row_limit_promotes(members):
    entity = {'PartitionKey': 'u', 'RowKey': 'alb'}
    album_store.set_all(entity, BIG[:100])
    assert not album_store.is_table_backed(entity)
    added = album_store.add(entity, BIG[100:])
    assert len(added) == 39900 and album_store.is_table_backed(entity) and album_store.count(entity) == 40000
    assert all(entity.get(k, '') == '' for k in entity if k.startswith('filenames'))


def test_without_a_members_table_oversize_still_raises(monkeypatch):
    monkeypatch.setattr(album_store, '_MEMBERS', None)
    with pytest.raises(album_store.AlbumTooLarge):
        album_store.add({'PartitionKey': 'u', 'RowKey': 'a'}, BIG)


def test_albums_above_the_inline_cap_live_in_the_members_table(members, monkeypatch):
    monkeypatch.setattr(album_store, 'INLINE_MAX_PHOTOS', 50)
    entity = {'PartitionKey': 'u', 'RowKey': 'alb'}
    album_store.set_all(entity, [f'a{i}.jpg' for i in range(40)])
    assert not album_store.is_table_backed(entity)
    album_store.add(entity, [f'b{i}.jpg' for i in range(20)])          # 60 > 50
    assert album_store.is_table_backed(entity) and album_store.count(entity) == 60
    assert all(entity.get(k, '') == '' for k in entity if k.startswith('filenames'))


def test_existing_filenames_lookup_on_the_library_database(tmp_path):
    import search_db
    path = str(tmp_path / 'l.sqlite')
    search_db.build_database([{'RowKey': f'p{i}.jpg', 'uploadDate': '2020-01-01T00:00:00+00:00'} for i in range(1200)], path)
    db = search_db.SearchDatabase(path)
    names = [f'p{i}.jpg' for i in range(0, 1200, 2)] + ['ghost.jpg']
    assert db.existing_filenames(names) == {f'p{i}.jpg' for i in range(0, 1200, 2)}


# --- smart album of one big upload day -----------------------------------------------------------

def test_smart_album_grouping_is_not_quadratic_and_keeps_order():
    import time
    rows = [{'RowKey': f'p{i:06d}.jpg', 'uploadDate': '2026-11-22T10:00:00+00:00'} for i in range(60000)]
    rows += rows[:1000]                                                   # duplicates are collapsed
    started = time.monotonic()
    groups = app._smart_album_candidates('u1', 'recent-upload', rows)
    assert time.monotonic() - started < 10
    assert len(groups) == 1 and len(groups[0]['filenames']) == 60000
    assert groups[0]['filenames'][:2] == ['p000000.jpg', 'p000001.jpg']


def test_failed_member_write_leaves_no_orphan_members(monkeypatch):
    members = FakeTable()
    monkeypatch.setattr(album_store, '_MEMBERS', members)
    real = members.submit_transaction
    calls = []

    def flaky(operations):
        calls.append(1)
        if len(calls) > 2:
            raise RuntimeError('storage down')
        real(operations)
    members.submit_transaction = flaky
    members.upsert_entity = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('storage down'))
    entity = {'PartitionKey': 'u1', 'RowKey': 'al'}
    with pytest.raises(RuntimeError):
        album_store.set_all(entity, [f'p{i:05d}.jpg' for i in range(5000)])
    assert 'storage' not in entity and not [k for k in members.rows if k[0] == 'al']


def test_big_album_members_are_written_in_parallel_batches_and_all_present(monkeypatch):
    members = FakeTable()
    monkeypatch.setattr(album_store, '_MEMBERS', members)
    names = [f'p{i:05d}.jpg' for i in range(28169)]
    entity = {'PartitionKey': 'u1', 'RowKey': 'al'}
    album_store.set_all(entity, names)
    assert album_store.count(entity) == 28169 and album_store.members_intact(entity, names)
    assert len([k for k in members.rows if k[0] == 'al']) == 28169


def test_autocreate_restores_members_of_an_existing_album_that_opens_empty(monkeypatch):
    members = FakeTable()
    monkeypatch.setattr(album_store, '_MEMBERS', members)
    names = [f'p{i:05d}.jpg' for i in range(3000)]
    broken = {'PartitionKey': 'u1', 'RowKey': 'al', 'name': 'Uploaded: Nov 22, 2026', 'storage': 'table', 'photoCount': 3000}
    saved = []
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_albums_table_available', lambda: True)
    monkeypatch.setattr(app, 'albums_table_client', type('T', (), {'query_entities': lambda self, q: [broken]})())
    monkeypatch.setattr(app, '_save_album_entity', lambda e: saved.append(e))
    monkeypatch.setattr(app, '_smart_album_candidates', lambda uid, rule, rows: [{'name': 'Uploaded: Nov 22, 2026', 'filenames': names}])
    import search_db
    monkeypatch.setattr(search_db, 'open_database', lambda uid, **k: None)
    monkeypatch.setattr(app, '_iter_metadata_rows_for_user', lambda *a, **k: iter([]))
    with app.app.test_request_context('/api/albums/autocreate', method='POST', json={'rule': 'recent-upload'}):
        albums.create_smart_album_now('u1', 'recent-upload')
    assert saved and album_store.members_intact(broken, names)
    assert album_store.page(broken, 0, 5)[0] == names[:5]


def test_recent_smart_album_groups_newest_first_by_location_and_clothing(monkeypatch):
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(app, '_smart_album_recent_cutoff', lambda: now - timedelta(days=30))
    day = lambda n: (now - timedelta(days=n)).isoformat()
    rows = [
        {'RowKey': 'old.jpg', 'uploadDate': day(90), 'locationCity': 'Paris', 'locationCountry': 'France', 'tags': '["jacket"]'},
        {'RowKey': 'a.jpg', 'uploadDate': day(5), 'locationCity': 'Paris', 'locationCountry': 'France', 'tags': '["jacket", "dog"]'},
        {'RowKey': 'b.jpg', 'uploadDate': day(2), 'locationCity': 'Paris', 'locationCountry': 'France', 'tags': '["jacket"]'},
        {'RowKey': 'c.jpg', 'uploadDate': day(1), 'tags': '["dog"]'},       # no place, no clothing: in no group
    ]
    groups = {g['name'].split(' (')[0]: g for g in app._smart_album_candidates('u', 'recent', rows)}
    assert set(groups) == {'Recent location: Paris, France', 'Recent clothing: Jacket'}
    assert groups['Recent clothing: Jacket']['filenames'] == ['b.jpg', 'a.jpg']
    assert groups['Recent location: Paris, France']['filenames'] == ['b.jpg', 'a.jpg']
