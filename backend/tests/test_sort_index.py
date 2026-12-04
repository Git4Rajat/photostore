"""Unit tests for the sort index (storage_utils.get_user_sort_index and
friends), added to let the gallery paginate client-side instead of
materializing and sorting the whole library on every /photos request.

Mirrors test_lexical_index.py's structure closely -- the sort index reuses
the exact same blob + manifest + dirty-Table + incremental-merge +
serve-stale-and-background-rebuild machinery as the lexical index, just with
its own blob pair/manifest/dirty-partition so a rating/likes edit (which
never affects lexical/vector content) doesn't trigger their expensive
OCR/tag/embedding rebuild. See _SORT_INDEX_RELEVANT_FIELDS and
touch_user_sort_index_dirty in storage_utils.py.
"""
from __future__ import annotations

import gzip
import json
import threading
import time

import pytest

import app
from routes.photos import photos_sort_index
import storage_utils
from tests.fakes import FakeTable


class _FakeBlob:
    def __init__(self, store: dict, key: str) -> None:
        self._store = store
        self._key = key

    def upload_blob(self, data, overwrite=True, content_settings=None):
        self._store[self._key] = data

    def download_blob(self):
        if self._key not in self._store:
            raise KeyError(self._key)
        return _Downloaded(self._store[self._key])

    def delete_blob(self):
        self._store.pop(self._key, None)


class _Downloaded:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def readall(self) -> bytes:
        return self._data


class _FakeBlobServiceClient:
    def __init__(self) -> None:
        self.blobs: dict = {}

    def get_blob_client(self, container, blob):
        return _FakeBlob(self.blobs, f'{container}/{blob}')


def _seed_row(table: FakeTable, user_id: str, filename: str, **overrides) -> None:
    row = {'PartitionKey': user_id, 'RowKey': filename, **overrides}
    table.upsert_entity(row)


@pytest.fixture
def sort_ctx(monkeypatch):
    table = FakeTable()
    dirty_table = FakeTable()
    blob_service = _FakeBlobServiceClient()
    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', table)
    monkeypatch.setitem(storage_utils._CTX, 'search_index_dirty_table_client', dirty_table)
    monkeypatch.setitem(storage_utils._CTX, 'blob_service_client', blob_service)
    monkeypatch.setitem(storage_utils._CTX, 'blob_lexical_index_container', 'lexical-index')
    yield table, dirty_table, blob_service


# --- _build_user_sort_index_snapshot -----------------------------------------

def test_build_snapshot_projects_only_sort_relevant_fields(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(
        table, 'lib-A', 'photo.jpg',
        rating=4, likes=2, uploadDate='2026-01-01T00:00:00+00:00',
        tags='["dog"]', ocrText='hello', photoEmbedding='[0.1]',
    )

    snapshot = storage_utils._build_user_sort_index_snapshot('lib-A', 'v1')

    assert snapshot is not None
    assert len(snapshot.rows) == 1
    row = snapshot.rows[0]
    assert set(row.keys()) == {'RowKey', 'captureDate', 'dateSource', 'rating', 'likes', 'uploadDate', 'thumb', 'gallery'}
    assert row['rating'] == 4
    assert row['likes'] == 2
    assert row['uploadDate'] == '2026-01-01T00:00:00+00:00'
    assert 'tags' not in row
    assert 'ocrText' not in row
    assert 'photoEmbedding' not in row


def test_build_snapshot_leaves_a_photo_with_no_capture_date_undated(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-A', 'no-exif.jpg', uploadDate='2026-03-15T10:00:00+00:00')
    _seed_row(table, 'lib-A', 'set-by-hand.jpg', uploadDate='2026-03-15T10:00:00+00:00', userCaptureDate='1998-07-14')

    rows = {r['RowKey']: r for r in storage_utils._build_user_sort_index_snapshot('lib-A', 'v1').rows}

    assert rows['no-exif.jpg']['captureDate'] is None and rows['no-exif.jpg']['dateSource'] == 'none'
    assert rows['set-by-hand.jpg']['captureDate'] == '1998-07-14T12:00:00'
    assert rows['set-by-hand.jpg']['dateSource'] == 'user'


def test_build_snapshot_skips_deleted_and_missing_filename_rows(sort_ctx):
    table, _, _ = sort_ctx
    table.rows[('lib-A', '')] = {'PartitionKey': 'lib-A', 'RowKey': ''}
    _seed_row(table, 'lib-A', 'gone.jpg', processing_state='deleted')
    _seed_row(table, 'lib-A', 'real.jpg')

    snapshot = storage_utils._build_user_sort_index_snapshot('lib-A', 'v1')

    assert [row['RowKey'] for row in snapshot.rows] == ['real.jpg']


def test_build_snapshot_returns_none_when_table_unconfigured(monkeypatch):
    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', None)
    assert storage_utils._build_user_sort_index_snapshot('lib-A', 'v1') is None


@pytest.mark.parametrize('kind', ['sort', 'access'])
def test_full_and_incremental_catalogs_exclude_reservations_until_finalized(sort_ctx, monkeypatch, kind):
    table, _, _ = sort_ctx
    refresh = getattr(storage_utils, f'refresh_user_{kind}_index')
    load = getattr(storage_utils, f'_load_{kind}_index_blob')
    # A projection-aware fake ensures the full scan sees the tracking fields.
    query = table.query_entities

    def projected_query(filter_str, select=None, **kwargs):
        for row in query(filter_str, **kwargs):
            yield {k: v for k, v in row.items() if select is None or k in select}

    table.query_entities = projected_query
    _seed_row(table, 'lib-reserved', 'pending.png', pendingAnonymousBlob='reserved',
              upload_started_at='2026-10-27T19:21:30+00:00', thumbnail_status='running')
    _seed_row(table, 'lib-reserved', 'legacy.jpg')
    refresh('lib-reserved', source_version='v1', force_full=True)
    assert [r['RowKey'] for r in load('lib-reserved').rows] == ['legacy.jpg']

    # Simulate a catalog built before the fix, then dirty its leaked row.
    with monkeypatch.context() as old_code:
        old_code.setattr(storage_utils, 'is_upload_reservation_only', lambda row: False)
        refresh('lib-reserved', source_version='old-catalog', force_full=True)
    assert len(load('lib-reserved').rows) == 2
    storage_utils._mark_search_index_dirty_filenames('lib-reserved', ['pending.png'], kinds={kind})
    refresh('lib-reserved', source_version='v2')
    assert [r['RowKey'] for r in load('lib-reserved').rows] == ['legacy.jpg']

    _seed_row(table, 'lib-reserved', 'pending.png', anonymousImageId='reserved',
              uploadDate='2026-10-28T09:00:00+00:00', thumbnail_status='pending')
    storage_utils._mark_search_index_dirty_filenames('lib-reserved', ['pending.png'], kinds={kind})
    refresh('lib-reserved', source_version='v3')
    assert {r['RowKey'] for r in load('lib-reserved').rows} == {'legacy.jpg', 'pending.png'}


def test_build_snapshot_returns_none_on_query_exception_not_empty_rows(monkeypatch):
    class _BoomTable:
        def query_entities(self, filter_str):
            raise RuntimeError('table storage hiccup')

    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', _BoomTable())
    assert storage_utils._build_user_sort_index_snapshot('lib-A', 'v1') is None


# --- serialize / deserialize round trip --------------------------------------

def test_gallery_tile_projection_matches_photo_summary_without_heavy_payloads(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-tile', 'a.jpg', likedBy='["lib-tile"]', rotation=-90,
              tags='["beach", "stockholm"]', locationCity='Stockholm', peopleIds='["person-1"]',
              processing_metadata=json.dumps({'client_thumbnail': {'rotationDegrees': 450}, 'ocr': {'text': 'x' * 10000}}),
              thumbnail_status='done', face_status='running', ocrText='x' * 10000,
              photoEmbedding='[1,2,3]')
    tile = storage_utils._build_user_sort_index_snapshot('lib-tile', 'v1').rows[0]['gallery']
    assert tile['liked'] is True
    assert tile['rotation'] == 270
    assert tile['thumbnailRotation'] == 90
    assert tile['tags'] == ['beach']
    assert tile['personIds'] == ['person-1']
    assert tile['processing']['thumbnail'] == 'done'
    assert tile['processing']['face'] == 'running'
    assert 'ocrText' not in json.dumps(tile)
    assert 'photoEmbedding' not in json.dumps(tile)
    assert len(json.dumps(tile)) < 600


def test_gallery_tile_projection_tolerates_malformed_optional_metadata():
    tile = storage_utils._sort_index_row({'RowKey': 'a.jpg', 'rotation': 'bad',
                                        'likedBy': '{', 'peopleIds': '{', 'processing_metadata': '[]'})['gallery']
    assert tile['rotation'] == tile['thumbnailRotation'] == 0
    assert tile['liked'] is False
    assert tile['personIds'] == []


def test_incremental_refresh_updates_gallery_tile_and_removes_deleted_photo(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-tile', 'a.jpg', rotation=0, thumbnail_status='pending')
    _seed_row(table, 'lib-tile', 'b.jpg')
    storage_utils.refresh_user_sort_index('lib-tile', source_version='v1')
    _seed_row(table, 'lib-tile', 'a.jpg', rotation=90, thumbnail_status='done', peopleIds='["p1"]')
    _seed_row(table, 'lib-tile', 'b.jpg', processing_state='deleted')
    storage_utils.touch_user_sort_index_dirty('lib-tile', ['a.jpg', 'b.jpg'])
    storage_utils.refresh_user_sort_index('lib-tile', source_version='v2')
    rows = storage_utils._load_sort_index_blob('lib-tile').rows
    assert [row['RowKey'] for row in rows] == ['a.jpg']
    assert rows[0]['gallery']['rotation'] == 90
    assert rows[0]['gallery']['processing']['thumbnail'] == 'done'
    assert rows[0]['gallery']['personIds'] == ['p1']


def test_incremental_refresh_keeps_previous_snapshot_on_transient_read_failure(sort_ctx, monkeypatch):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-read-failure', 'a.jpg', rating=1)
    storage_utils.refresh_user_sort_index('lib-read-failure', source_version='v1')
    storage_utils.touch_user_sort_index_dirty('lib-read-failure', ['a.jpg'])
    previous = storage_utils._load_sort_index_manifest('lib-read-failure')

    def fail_read(**kwargs):
        raise RuntimeError('temporary table failure')

    monkeypatch.setattr(table, 'get_entity', fail_read)
    assert storage_utils.refresh_user_sort_index('lib-read-failure', source_version='v2') is None
    assert storage_utils._load_sort_index_manifest('lib-read-failure') == previous
    assert storage_utils._load_sort_index_blob('lib-read-failure').rows[0]['rating'] == 1
    assert storage_utils._get_dirty_search_index_filenames('lib-read-failure', 'sort') == {'a.jpg'}


def test_incremental_refresh_removes_only_confirmed_missing_rows(sort_ctx, monkeypatch):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-missing', 'a.jpg')
    storage_utils.refresh_user_sort_index('lib-missing', source_version='v1')
    storage_utils.touch_user_sort_index_dirty('lib-missing', ['a.jpg'])

    def missing(**kwargs):
        raise storage_utils.ResourceNotFoundError('photo deleted')

    monkeypatch.setattr(table, 'get_entity', missing)
    assert storage_utils.refresh_user_sort_index('lib-missing', source_version='v2') is not None
    assert storage_utils._load_sort_index_blob('lib-missing').rows == []


def test_refresh_keeps_previous_snapshot_and_dirty_marks_on_upload_failure(sort_ctx, monkeypatch):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-upload-failure', 'a.jpg', rating=1)
    storage_utils.refresh_user_sort_index('lib-upload-failure', source_version='v1')
    _seed_row(table, 'lib-upload-failure', 'a.jpg', rating=5)
    storage_utils.touch_user_sort_index_dirty('lib-upload-failure', ['a.jpg'])
    previous = storage_utils._load_sort_index_manifest('lib-upload-failure')

    def fail_upload(*args, **kwargs):
        raise RuntimeError('temporary blob failure')

    monkeypatch.setattr(storage_utils, '_upload_file_to_blob', fail_upload)
    assert storage_utils.refresh_user_sort_index('lib-upload-failure', source_version='v2') is None
    assert storage_utils._load_sort_index_manifest('lib-upload-failure') == previous
    assert storage_utils._load_sort_index_blob('lib-upload-failure').rows[0]['rating'] == 1
    assert storage_utils._get_dirty_search_index_filenames('lib-upload-failure', 'sort') == {'a.jpg'}


def test_sort_tile_updates_coalesce_dirty_marks(sort_ctx, monkeypatch):
    _, dirty, _ = sort_ctx
    monkeypatch.setattr(storage_utils, '_schedule_dirty_flush', lambda: None)
    for _ in range(7):
        storage_utils.touch_user_sort_index_dirty('lib-coalesce', ['a.jpg', 'b.jpg'])
    assert dirty.rows == {}
    assert storage_utils._get_dirty_search_index_filenames('lib-coalesce', 'sort') == {'a.jpg', 'b.jpg'}
    assert len(dirty.submit_transaction_calls) == 1
    assert len(dirty.submit_transaction_calls[0]) == 2
    storage_utils._get_dirty_search_index_filenames('lib-coalesce', 'lexical')


def test_processing_sort_touch_wakes_search_delta_scope_when_durable(monkeypatch):
    calls = []
    monkeypatch.setattr(storage_utils, 'DURABLE_INDEX_UPDATES', True)
    monkeypatch.setattr(storage_utils, 'METADATA_INDEX_REQUEST_HOOK',
                        lambda user, scope: calls.append((user, scope)) or 'queued')
    monkeypatch.setattr(storage_utils, 'sort_index_skipped', lambda user: True)
    monkeypatch.setattr(storage_utils, '_mark_search_index_dirty_filenames', lambda *args, **kwargs: None)
    storage_utils.touch_user_sort_index_dirty('lib-status', ['a.jpg'])
    assert calls == [('lib-status', 'search')]


@pytest.mark.parametrize('batched', [False, True])
def test_processing_status_write_dirties_gallery_index(sort_ctx, monkeypatch, batched):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-status', 'a.jpg')
    calls = []
    monkeypatch.setattr(storage_utils, 'touch_user_sort_index_dirty', lambda *args: calls.append(args))
    if batched:
        storage_utils._flush_processing_status_batch('lib-status', 'a.jpg', [{'step': 'thumbnail', 'status': 'done'}])
    else:
        storage_utils.update_processing_status('lib-status', 'a.jpg', 'thumbnail', 'done')
    assert calls == [('lib-status', ['a.jpg'])]


def test_serialize_round_trip_via_gzip_json():
    snapshot = storage_utils.LexicalIndexSnapshot(
        user_id='lib-A', source_version='v1', schema_version='v1',
        updated_at='v1', rows=[{'RowKey': 'a.jpg', 'rating': 3, 'likes': 0, 'uploadDate': None, 'captureDate': None}],
    )

    raw = storage_utils._serialize_sort_index(snapshot)
    parsed = json.loads(gzip.decompress(raw).decode('utf-8'))

    assert parsed['sourceVersion'] == 'v1'
    assert parsed['schemaVersion'] == 'v1'
    assert parsed['rows'][0]['RowKey'] == 'a.jpg'
    assert parsed['rows'][0]['rating'] == 3


def test_refresh_then_get_round_trips_through_the_fake_blob_service(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-B', 'a.jpg', rating=5, likes=1, tags='["cat"]')

    refreshed = storage_utils.refresh_user_sort_index('lib-B', source_version='v1')
    assert refreshed is not None
    storage_utils.invalidate_user_sort_index_cache('lib-B')  # force the blob path, not the in-memory cache

    result = storage_utils.get_user_sort_index('lib-B', allow_refresh=False)

    assert result is not None
    assert len(result['rows']) == 1
    assert result['rows'][0]['RowKey'] == 'a.jpg'
    assert result['rows'][0]['rating'] == 5
    assert 'tags' not in result['rows'][0]


def test_get_user_sort_index_returns_none_without_refresh_when_never_built(sort_ctx):
    assert storage_utils.get_user_sort_index('lib-never-built', allow_refresh=False) is None


def test_get_user_sort_index_builds_on_first_call_with_allow_refresh(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-C', 'a.jpg')

    result = storage_utils.get_user_sort_index('lib-C', allow_refresh=True)

    assert result is not None
    assert [row['RowKey'] for row in result['rows']] == ['a.jpg']


def test_get_user_sort_index_returned_rows_are_a_copy_not_the_shared_cache(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-D', 'a.jpg', rating=1)

    first = storage_utils.get_user_sort_index('lib-D', allow_refresh=True)
    first['rows'][0]['rating'] = 999
    second = storage_utils.get_user_sort_index('lib-D', allow_refresh=True)

    assert second['rows'][0]['rating'] == 1


# --- independence from the lexical/vector indexes ----------------------------
# The entire point of a separate blob/manifest: a rating/likes edit must
# dirty ONLY the sort index, never trigger the lexical index's expensive
# full OCR/tag/embedding rebuild.

def test_touch_user_sort_index_dirty_does_not_touch_lexical_or_vector_state(monkeypatch):
    calls = []
    monkeypatch.setattr(storage_utils, 'touch_user_vector_index_state', lambda *a, **k: calls.append('vector'))
    monkeypatch.setattr(storage_utils, 'touch_user_lexical_index_state', lambda *a, **k: calls.append('lexical'))
    monkeypatch.setattr(storage_utils, 'touch_user_tag_embedding_index_state', lambda *a, **k: calls.append('tag'))

    storage_utils.touch_user_sort_index_dirty('lib-E', ['a.jpg'])

    assert calls == []


def test_touch_user_search_indexes_state_now_also_touches_sort(monkeypatch):
    calls = []
    monkeypatch.setattr(storage_utils, 'touch_user_vector_index_state', lambda *a, **k: calls.append('vector'))
    monkeypatch.setattr(storage_utils, 'touch_user_lexical_index_state', lambda *a, **k: calls.append('lexical'))
    monkeypatch.setattr(storage_utils, 'touch_user_tag_embedding_index_state', lambda *a, **k: calls.append('tag'))
    monkeypatch.setattr(storage_utils, 'touch_user_sort_index_state', lambda *a, **k: calls.append('sort'))

    storage_utils.touch_user_search_indexes_state('lib-F')

    assert set(calls) == {'vector', 'lexical', 'tag', 'sort'}


def test_metadata_updates_affect_sort_index_field_set():
    assert storage_utils.metadata_updates_affect_sort_index({'rating': 5}) is True
    assert storage_utils.metadata_updates_affect_sort_index({'likes': 1}) is True
    assert storage_utils.metadata_updates_affect_sort_index({'likedBy': '[]'}) is True
    assert storage_utils.metadata_updates_affect_sort_index({'tags': '[]'}) is True
    assert storage_utils.metadata_updates_affect_sort_index({'rotation': 90}) is True
    assert storage_utils.metadata_updates_affect_sort_index({'thumbnail_status': 'done'}) is True
    assert storage_utils.metadata_updates_affect_sort_index({'ocrText': 'text'}) is False
    assert storage_utils.metadata_updates_affect_sort_index({}) is False


def test_update_metadata_fields_rating_change_dirties_sort_not_search_indexes(sort_ctx, monkeypatch):
    """End-to-end: a plain rating write through _update_metadata_fields must
    mark the sort index dirty and leave the lexical/vector/tag-embedding
    indexes alone."""
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-G', 'a.jpg', rating=1)

    search_calls = []
    sort_calls = []
    monkeypatch.setattr(storage_utils, 'touch_user_search_indexes_state', lambda *a, **k: search_calls.append((a, k)))
    monkeypatch.setattr(storage_utils, 'touch_user_sort_index_dirty', lambda *a, **k: sort_calls.append((a, k)))

    storage_utils._update_metadata_fields('lib-G', 'a.jpg', {'rating': 5})

    assert search_calls == []
    assert sort_calls == [(('lib-G', ['a.jpg']), {})]


def test_update_metadata_fields_tag_change_still_dirties_search_indexes_not_sort(sort_ctx, monkeypatch):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-G2', 'a.jpg', tags='[]')

    search_calls = []
    sort_calls = []
    monkeypatch.setattr(storage_utils, 'touch_user_search_indexes_state', lambda *a, **k: search_calls.append((a, k)))
    monkeypatch.setattr(storage_utils, 'touch_user_sort_index_dirty', lambda *a, **k: sort_calls.append((a, k)))

    storage_utils._update_metadata_fields('lib-G2', 'a.jpg', {'tags': '["dog"]'})

    assert len(search_calls) == 1
    assert sort_calls == []


# --- serve-stale-while-rebuilding-in-background ------------------------------

@pytest.fixture
def background_sort_finished(monkeypatch):
    finished = threading.Event()
    refresh = storage_utils.refresh_user_sort_index

    def track_refresh(*args, **kwargs):
        try:
            return refresh(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(storage_utils, 'refresh_user_sort_index', track_refresh)
    return finished


def test_touch_marks_dirty_and_serves_stale_while_rebuilding_in_background(sort_ctx, background_sort_finished):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-H', 'a.jpg', rating=1)
    storage_utils.get_user_sort_index('lib-H', allow_refresh=True)
    background_sort_finished.clear()

    _seed_row(table, 'lib-H', 'a.jpg', rating=9)  # rating changed
    storage_utils.touch_user_sort_index_dirty('lib-H', ['a.jpg'])

    immediate = storage_utils.get_user_sort_index('lib-H', allow_refresh=True)
    assert immediate['rows'][0]['rating'] == 1  # stale snapshot, served immediately

    assert background_sort_finished.wait(timeout=5), 'background sort index rebuild never completed'

    result = storage_utils.get_user_sort_index('lib-H', allow_refresh=True)
    assert result['rows'][0]['rating'] == 9


def test_get_user_sort_index_never_blocks_once_a_stale_snapshot_exists(sort_ctx, monkeypatch):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-I', 'a.jpg')
    storage_utils.get_user_sort_index('lib-I', allow_refresh=True)  # cold-start build, synchronous
    storage_utils.touch_user_sort_index_state('lib-I')
    # No filenames marked dirty in the dirty-filenames table below, so without
    # this, refresh_user_sort_index's incremental-merge branch would take an
    # empty dirty set as "nothing to refetch" and return instantly without
    # ever calling the (slow, monkeypatched) full builder this test exercises
    # -- forcing the full-rebuild fallback path, same as a real dirty-table
    # outage would.
    monkeypatch.setitem(storage_utils._CTX, 'search_index_dirty_table_client', None)

    entered = threading.Event()
    release = threading.Event()

    real_query = table.query_entities

    def slow_query(*args, **kwargs):
        entered.set()
        release.wait(timeout=5)
        return real_query(*args, **kwargs)

    table.query_entities = slow_query

    start = time.monotonic()
    result = storage_utils.get_user_sort_index('lib-I', allow_refresh=True)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, f'get_user_sort_index blocked for {elapsed:.2f}s on a warm-but-dirty index'
    assert [row['RowKey'] for row in result['rows']] == ['a.jpg']  # stale snapshot, served immediately
    assert entered.wait(timeout=5), 'background rebuild never started'

    release.set()
    lock = storage_utils._SORT_INDEX_REBUILD_LOCKS.lock_for('lib-I')
    for _ in range(50):
        if lock.acquire(blocking=False):
            lock.release()
            break
        time.sleep(0.05)
    else:
        pytest.fail('background sort index rebuild never completed')


# --- incremental merge: only dirty filenames are re-read ---------------------

def test_refresh_incremental_merge_only_refetches_dirty_filenames(sort_ctx):
    table, dirty_table, _ = sort_ctx
    _seed_row(table, 'lib-J', 'a.jpg', rating=1)
    _seed_row(table, 'lib-J', 'b.jpg', rating=2)
    storage_utils.refresh_user_sort_index('lib-J', source_version='v1')

    _seed_row(table, 'lib-J', 'b.jpg', rating=99)
    storage_utils.touch_user_sort_index_dirty('lib-J', ['b.jpg'])

    fetched = []
    real_get_entity = table.get_entity

    def spying_get_entity(partition_key, row_key):
        fetched.append(row_key)
        return real_get_entity(partition_key, row_key)

    table.get_entity = spying_get_entity

    refreshed = storage_utils.refresh_user_sort_index('lib-J', source_version='v2')

    assert fetched == ['b.jpg']  # a.jpg was carried over from the existing snapshot, not re-fetched
    assert refreshed.rows == []  # rows live in the blob, never in the returned snapshot
    by_name = {row['RowKey']: row for row in storage_utils._load_sort_index_blob('lib-J').rows}
    assert by_name['a.jpg']['rating'] == 1
    assert by_name['b.jpg']['rating'] == 99


# --- crossover: a large dirty set re-scans instead of point-reading ----------

def test_dirty_set_too_large_to_merge_thresholds(monkeypatch):
    monkeypatch.setattr(storage_utils, '_INDEX_MERGE_MAX_DIRTY_ABS', 2000)
    # concurrency=10, point_read=10ms -> merge_ms = ceil(dirty/10)*10.
    # scan=1ms/row -> scan_ms = rows. Round numbers to keep the arithmetic
    # legible: merge cost and scan cost are compared directly, not via a
    # fixed fraction of the library (see _dirty_set_too_large_to_merge).
    monkeypatch.setattr(storage_utils, '_INDEX_MERGE_CONCURRENCY', 10)
    monkeypatch.setattr(storage_utils, '_INDEX_MERGE_POINT_READ_MS', 10.0)
    monkeypatch.setattr(storage_utils, '_INDEX_MERGE_SCAN_MS_PER_ROW', 1.0)
    # Below the absolute floor -> always stay on the cheap point-read merge,
    # no matter how large the library is (not even reached: a huge scan would
    # obviously win on cost, but the floor short-circuits before computing it).
    monkeypatch.setattr(storage_utils, '_library_row_count', lambda _u: 1_000_000)
    assert storage_utils._dirty_set_too_large_to_merge('u', 1999) is False
    # Past the floor: dirty=2000 -> merge_ms=2000, a 10k-row library's
    # scan_ms=10000 -> merge is cheaper, still merge.
    monkeypatch.setattr(storage_utils, '_library_row_count', lambda _u: 10_000)
    assert storage_utils._dirty_set_too_large_to_merge('u', 2000) is False
    # Same dirty count against a library small enough that scanning it beats
    # merging: 1,500 rows -> scan_ms=1500 < merge_ms=2000 -> scan.
    monkeypatch.setattr(storage_utils, '_library_row_count', lambda _u: 1_500)
    assert storage_utils._dirty_set_too_large_to_merge('u', 2000) is True
    # Past the floor but a huge library -> merge stays far cheaper than scan.
    monkeypatch.setattr(storage_utils, '_library_row_count', lambda _u: 1_000_000)
    assert storage_utils._dirty_set_too_large_to_merge('u', 2000) is False
    # Library size unknown (no search DB yet) but past the floor -> scan.
    monkeypatch.setattr(storage_utils, '_library_row_count', lambda _u: 0)
    assert storage_utils._dirty_set_too_large_to_merge('u', 5000) is True


def test_large_dirty_set_takes_full_scan_not_per_row_point_reads(sort_ctx, monkeypatch):
    table, _dirty_table, _ = sort_ctx
    _seed_row(table, 'lib-X', 'a.jpg', rating=1)
    _seed_row(table, 'lib-X', 'b.jpg', rating=2)
    _seed_row(table, 'lib-X', 'c.jpg', rating=3)
    storage_utils.refresh_user_sort_index('lib-X', source_version='v1')

    # Force the crossover with a tiny floor; the fixture has no search DB so
    # _library_row_count returns 0 -> any dirty set past the floor re-scans.
    monkeypatch.setattr(storage_utils, '_INDEX_MERGE_MAX_DIRTY_ABS', 2)
    _seed_row(table, 'lib-X', 'b.jpg', rating=99)
    _seed_row(table, 'lib-X', 'c.jpg', rating=98)
    storage_utils.touch_user_sort_index_dirty('lib-X', ['b.jpg', 'c.jpg'])

    fetched: list = []
    real_get_entity = table.get_entity
    def spying_get_entity(partition_key, row_key):
        fetched.append(row_key)
        return real_get_entity(partition_key, row_key)
    table.get_entity = spying_get_entity

    scans: list = []
    real_query = table.query_entities
    def counting_query(filter_str, select=None, **kwargs):
        scans.append(filter_str)
        return real_query(filter_str, select=select, **kwargs)
    table.query_entities = counting_query

    storage_utils.refresh_user_sort_index('lib-X', source_version='v2')

    assert fetched == []        # crossover: no per-dirty-file point reads
    assert len(scans) >= 1      # it took the bulk query_entities branch instead
    by_name = {row['RowKey']: row for row in storage_utils._load_sort_index_blob('lib-X').rows}
    assert by_name['a.jpg']['rating'] == 1
    assert by_name['b.jpg']['rating'] == 99
    assert by_name['c.jpg']['rating'] == 98


# --- cleanup -------------------------------------------------------------

def test_delete_user_sort_index_data_removes_blobs_and_cache(sort_ctx):
    table, _, blob_service = sort_ctx
    _seed_row(table, 'lib-K', 'a.jpg')
    storage_utils.get_user_sort_index('lib-K', allow_refresh=True)
    assert storage_utils._SORT_INDEX_CACHE.get('lib-K') is not None

    storage_utils.delete_user_sort_index_data('lib-K')

    assert storage_utils._SORT_INDEX_CACHE.get('lib-K') is None
    container, blob_name = storage_utils.get_sort_index_blob_location('lib-K')
    assert f'{container}/{blob_name}' not in blob_service.blobs


# --- GET /api/photos/sort-index route ----------------------------------------
# The "not available" case deliberately returns 200 (not 503): a 503 here
# would hit httpClient.ts's cold-start retry loop (any 503 is treated as "the
# ingress rejected before reaching the app, safe to retry" -- see
# isRetriableColdStart), stalling the gallery for up to ~90s of retries before
# fetchPhotos's own fallback-to-legacy-endpoint path ever runs. This endpoint
# gates the primary gallery load, unlike photos_search_index (which 503s on
# its own "not available" case, fine there since it only gates a bonus search
# feature) -- so it needs the frontend to react immediately instead.

@pytest.fixture
def sort_index_route_ctx(monkeypatch):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('owner', None))


def test_photos_sort_index_returns_200_available_false_when_index_none(monkeypatch, sort_index_route_ctx):
    monkeypatch.setattr(app, 'get_index_manifest_summary', lambda uid, kind: None)

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert not isinstance(response, tuple)  # no explicit status -> Flask's default 200
    assert response.status_code == 200
    assert response.get_json() == {'available': False}


def test_photos_sort_index_returns_200_available_false_on_sas_mint_failure(monkeypatch, sort_index_route_ctx):
    monkeypatch.setattr(app, 'get_index_manifest_summary', lambda uid, kind: {'source_version': 'v1', 'updated_at': 'v1', 'dirty': False})

    def _boom(*a, **k):
        raise RuntimeError('storage account not configured')

    monkeypatch.setattr(app, 'get_sort_index_blob_location', _boom)

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert response.status_code == 200
    assert response.get_json() == {'available': False}


def test_photos_sort_index_returns_available_true_with_sas_url(monkeypatch, sort_index_route_ctx):
    monkeypatch.setattr(app, 'get_index_manifest_summary', lambda uid, kind: {'source_version': 'v2', 'updated_at': '2026-01-01', 'dirty': False})
    monkeypatch.setattr(app, 'get_sort_index_blob_location', lambda *a, **k: ('lexical-index', 'abc-sort.json.gz'))
    monkeypatch.setattr(app, '_create_stable_read_sas_url', lambda *a, **k: ('https://example.invalid/abc-sort.json.gz?sas', '2026-01-02'))

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert response.status_code == 200
    payload = response.get_json()
    assert payload['available'] is True
    assert payload['indexUrl'] == 'https://example.invalid/abc-sort.json.gz?sas'
    assert payload['sourceVersion'] == 'v2'
    assert payload['updatedAt'] == '2026-01-01'


def test_manifest_delta_sequence_reaches_the_sort_index_response(monkeypatch, sort_index_route_ctx):
    # Exercise the real summary/route boundary, not a pre-composed summary.
    monkeypatch.setattr(storage_utils, '_load_sort_index_manifest', lambda _: {
        'sourceVersion': 'base-v1', 'rowCount': 2, 'deltaSeq': 2,
    })
    monkeypatch.setattr(app, 'get_index_manifest_summary', storage_utils.get_index_manifest_summary)
    monkeypatch.setattr(app, 'get_sort_index_blob_location', lambda _: ('catalog', 'sort-base'))
    monkeypatch.setattr(app, '_create_stable_read_sas_url', lambda container, blob: (f'https://storage.test/{blob}', 'later'))
    with app.app.test_request_context('/api/photos/sort-index'):
        payload = photos_sort_index().get_json()
    assert payload['available']
    assert payload['sourceVersion'] == 'base-v1'
    assert payload['deltaSeq'] == 2
    assert payload['deltaUrls'] == [
        f'https://storage.test/{storage_utils._sort_index_delta_blob_name("owner", seq)}' for seq in (1, 2)
    ]


def test_photos_sort_index_route_never_loads_the_data_blob(monkeypatch, sort_index_route_ctx):
    """Regression pin for the 2026-09-30 OOM: the gallery-load endpoint must
    mint the URL from the manifest only (get_index_manifest_summary), never
    get_user_sort_index -- that loads+caches the whole sort blob into this 1Gi
    process, the memory pattern that OOM-crash-looped backend."""
    monkeypatch.setattr(app, 'get_index_manifest_summary', lambda uid, kind: {'source_version': 'v3', 'updated_at': 'v3', 'dirty': False})
    monkeypatch.setattr(app, 'get_sort_index_blob_location', lambda *a, **k: ('lexical-index', 'abc-sort.json.gz'))
    monkeypatch.setattr(app, '_create_stable_read_sas_url', lambda *a, **k: ('https://example.invalid/abc?sas', 'exp'))

    def _boom(*a, **k):
        raise AssertionError('sort-index must not call get_user_sort_index (loads the blob)')

    monkeypatch.setattr(app, 'get_user_sort_index', _boom)

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert response.get_json()['available'] is True


def test_photos_sort_index_dirty_manifest_triggers_tools_rebuild(monkeypatch, sort_index_route_ctx):
    monkeypatch.setattr(app, 'get_index_manifest_summary', lambda uid, kind: {'source_version': 'v4', 'updated_at': 'v4', 'dirty': True})
    monkeypatch.setattr(app, 'get_sort_index_blob_location', lambda *a, **k: ('lexical-index', 'abc-sort.json.gz'))
    monkeypatch.setattr(app, '_create_stable_read_sas_url', lambda *a, **k: ('https://example.invalid/abc?sas', 'exp'))
    triggered = []
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda uid, **kw: triggered.append(uid))

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert triggered == ['owner']
    assert response.get_json()['available'] is True


def test_photos_sort_index_stale_schema_triggers_rebuild_even_when_not_dirty(monkeypatch, sort_index_route_ctx):
    """Schema-only staleness (e.g. a field's gating semantics changed server-
    side with no underlying photo data change) never sets the normal dirty
    flag -- a quiet library (no uploads/edits since the schema changed) would
    otherwise serve its stale snapshot forever, since ensure_user_sort_index_
    current only runs inside a light job that something else has to trigger
    first."""
    monkeypatch.setattr(app, 'get_index_manifest_summary',
                        lambda uid, kind: {'source_version': 'v5', 'updated_at': 'v5', 'dirty': False, 'schema_version': 'v2'})
    monkeypatch.setattr(app, 'get_sort_index_blob_location', lambda *a, **k: ('lexical-index', 'abc-sort.json.gz'))
    monkeypatch.setattr(app, '_create_stable_read_sas_url', lambda *a, **k: ('https://example.invalid/abc?sas', 'exp'))
    triggered = []
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda uid, **kw: triggered.append((uid, kw.get('reason'))))

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert triggered == [('owner', 'schema-upgrade')]
    assert response.get_json()['available'] is True


def test_photos_sort_index_missing_schema_version_is_not_treated_as_stale(monkeypatch, sort_index_route_ctx):
    """A manifest written before schema_version existed at all (absent, not a
    mismatched value) must not trigger a rebuild on every single read -- that
    would pointlessly rebuild every pre-existing manifest on this field's
    first deploy instead of only the ones a real schema bump marks stale."""
    monkeypatch.setattr(app, 'get_index_manifest_summary',
                        lambda uid, kind: {'source_version': 'v6', 'updated_at': 'v6', 'dirty': False})
    monkeypatch.setattr(app, 'get_sort_index_blob_location', lambda *a, **k: ('lexical-index', 'abc-sort.json.gz'))
    monkeypatch.setattr(app, '_create_stable_read_sas_url', lambda *a, **k: ('https://example.invalid/abc?sas', 'exp'))
    triggered = []
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda uid, **kw: triggered.append(uid))

    with app.app.test_request_context('/api/photos/sort-index'):
        response = photos_sort_index()

    assert triggered == []
    assert response.get_json()['available'] is True


# --- cold-build is non-blocking + column projection --------------------------

def test_build_snapshot_selects_only_narrow_columns(sort_ctx, monkeypatch):
    """Regression pin for the memory fix: the full-library build must SELECT a
    narrow column set (no photoEmbedding/semanticEmbedding/ocrText/etc.), or a
    cold build re-creates the very O(library-size) memory spike this index is
    meant to relieve."""
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-sel', 'a.jpg', rating=1)

    captured = {}
    real_query = table.query_entities

    def spying_query(filter_str, select=None):
        captured['select'] = select
        return real_query(filter_str, select=select)

    monkeypatch.setattr(table, 'query_entities', spying_query)

    storage_utils._build_user_sort_index_snapshot('lib-sel', 'v1')

    assert captured['select'] is not None, 'build must pass a select= projection, not scan all columns'
    assert 'photoEmbedding' not in captured['select']
    assert 'semanticEmbedding' not in captured['select']
    assert 'ocrText' not in captured['select']
    # ...but must keep everything captureDate derivation + the deleted filter need.
    for required in ('RowKey', 'processing_state', 'rating', 'likes', 'uploadDate', 'exifData', 'clientLastModified'):
        assert required in captured['select'], f'{required} missing from sort-index select'


def test_get_user_sort_index_cold_non_blocking_returns_none_then_builds_in_background(sort_ctx, background_sort_finished):
    """With allow_sync_build=False, a cold library (no snapshot ever built)
    returns None immediately WITHOUT running the full build inline, and kicks
    the build off-thread so the next read is fast. If it had built
    synchronously, the first call would have returned rows, not None."""
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-cold', 'a.jpg', rating=3)

    result = storage_utils.get_user_sort_index('lib-cold', allow_refresh=True, allow_sync_build=False)
    assert result is None  # did NOT block on a synchronous build

    assert background_sort_finished.wait(timeout=5), 'background sort index build never completed'

    built = storage_utils.get_user_sort_index('lib-cold', allow_refresh=False)
    assert built is not None
    assert [row['RowKey'] for row in built['rows']] == ['a.jpg']


def test_get_user_sort_index_cold_sync_build_default_still_builds_inline(sort_ctx):
    """Backward-compat pin: internal callers keep the default
    allow_sync_build=True and get a synchronous cold build (result in hand on
    the first call)."""
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-sync', 'a.jpg', rating=3)

    result = storage_utils.get_user_sort_index('lib-sync', allow_refresh=True)
    assert result is not None
    assert [row['RowKey'] for row in result['rows']] == ['a.jpg']


def test_streaming_refresh_holds_no_rows_in_memory(sort_ctx):
    import tracemalloc
    table, _, _ = sort_ctx
    for i in range(3000):
        _seed_row(table, 'lib-M', f'p{i}.jpg', rating=i % 5, uploadDate=f'2026-01-01T00:00:{i % 60:02d}+00:00', note='x' * 50 + str(i))
    tracemalloc.start()
    snapshot = storage_utils.refresh_user_sort_index('lib-M', source_version='v1')
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert snapshot.rows == []
    loaded = storage_utils._load_sort_index_blob('lib-M')
    assert len(loaded.rows) == 3000
    assert peak < 3 * 1024 * 1024, f'peak {peak / 1048576:.1f} MB'


def test_streaming_merge_drops_deleted_and_appends_new_rows(sort_ctx):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-N', 'a.jpg', rating=1)
    _seed_row(table, 'lib-N', 'b.jpg', rating=2)
    storage_utils.refresh_user_sort_index('lib-N', source_version='v1')
    _seed_row(table, 'lib-N', 'b.jpg', rating=2, processing_state='deleted')
    _seed_row(table, 'lib-N', 'c.jpg', rating=3)
    storage_utils.touch_user_sort_index_dirty('lib-N', ['b.jpg', 'c.jpg'])
    storage_utils.refresh_user_sort_index('lib-N', source_version='v2')
    rows = storage_utils._load_sort_index_blob('lib-N').rows
    assert [r['RowKey'] for r in rows] == ['a.jpg', 'c.jpg']


def test_sort_index_route_tells_huge_libraries_to_page_from_the_server(monkeypatch):
    from routes import photos
    import app as app_module
    monkeypatch.setattr(app_module, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app_module, 'get_index_manifest_summary',
                        lambda uid, kind: {'source_version': 'v1', 'updated_at': 'v1', 'dirty': False, 'row_count': photos.SORT_INDEX_CLIENT_MAX_ROWS + 1})
    monkeypatch.setattr(app_module, 'get_sort_index_blob_location', lambda uid: (_ for _ in ()).throw(AssertionError('no SAS for a huge library')))
    with app_module.app.test_request_context('/api/photos/sort-index'):
        payload = photos.photos_sort_index().get_json()
    assert payload == {'available': False, 'reason': 'library_too_large', 'rowCount': photos.SORT_INDEX_CLIENT_MAX_ROWS + 1}


def test_sort_index_route_still_serves_libraries_under_the_limit(monkeypatch):
    from routes import photos
    import app as app_module
    monkeypatch.setattr(app_module, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app_module, 'get_index_manifest_summary',
                        lambda uid, kind: {'source_version': 'v1', 'updated_at': 'v1', 'dirty': False, 'row_count': 5000})
    monkeypatch.setattr(app_module, 'get_sort_index_blob_location', lambda uid: ('c', 'b'))
    monkeypatch.setattr(app_module, '_create_stable_read_sas_url', lambda c, b: ('https://x/b?sig=1', 'later'))
    with app_module.app.test_request_context('/api/photos/sort-index'):
        payload = photos.photos_sort_index().get_json()
    assert payload['available'] is True and payload['indexUrl'].startswith('https://x/')


def test_sort_index_route_rebuilds_instead_of_serving_deltas_that_no_longer_exist(monkeypatch, sort_index_route_ctx):
    monkeypatch.setattr(app, 'get_index_manifest_summary', lambda uid, kind: {
        'source_version': 'base-v1', 'updated_at': 'u', 'dirty': False, 'delta_seq': 2})
    monkeypatch.setattr(storage_utils, 'sort_index_deltas_present', lambda uid, seq: False)
    triggered = []
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda uid, reason='', scope='': triggered.append((reason, scope)))
    with app.app.test_request_context('/api/photos/sort-index'):
        payload = photos_sort_index().get_json()
    assert payload == {'available': False}
    assert triggered == [('sort-delta-missing', 'light')]


class _FakeContainer:
    def __init__(self, names): self.names = names
    def list_blobs(self, name_starts_with=''):
        return [type('B', (), {'name': n})() for n in self.names if n.startswith(name_starts_with)]


class _FakeService:
    def __init__(self, names): self.container = _FakeContainer(names)
    def get_container_client(self, _): return self.container


def test_sort_index_deltas_present_detects_a_missing_slip(monkeypatch):
    names = [storage_utils._sort_index_delta_blob_name('lib-D', 1)]
    monkeypatch.setitem(storage_utils._CTX, 'blob_service_client', _FakeService(names))
    assert storage_utils.sort_index_deltas_present('lib-D', 1) is True
    assert storage_utils.sort_index_deltas_present('lib-D', 2) is False
    assert storage_utils.sort_index_deltas_present('lib-D', 0) is True


def test_sort_index_deltas_present_fails_open_when_storage_cannot_be_listed(monkeypatch):
    class _Broken:
        def get_container_client(self, _): raise RuntimeError('down')
    monkeypatch.setitem(storage_utils._CTX, 'blob_service_client', _Broken())
    assert storage_utils.sort_index_deltas_present('lib-D', 3) is True


# --- wave incremental publish (sort/access merge instead of full scan) --------

def _stored_rows(kind, user):
    load = storage_utils._load_sort_index_blob if kind == 'sort' else storage_utils._load_access_index_blob
    return sorted(load(user).rows, key=lambda r: r['RowKey'])


@pytest.mark.parametrize('kind', ['sort', 'access'])
def test_wave_merge_equals_full_rebuild(sort_ctx, monkeypatch, kind):
    table, dirty_table, _ = sort_ctx
    monkeypatch.setattr(storage_utils, 'WAVE_INCREMENTAL_PUBLISH', True)
    refresh = getattr(storage_utils, f'refresh_user_{kind}_index')
    for name in ('a.jpg', 'b.jpg', 'c.jpg'):
        _seed_row(table, 'lib-W', name, rating=1, thumbnail_status='done')
    refresh('lib-W', source_version='v1', force_full=True)

    # A wave writes without any dirty marking: change one row, add one, delete one.
    _seed_row(table, 'lib-W', 'b.jpg', rating=7, thumbnail_status='done')
    _seed_row(table, 'lib-W', 'd.jpg', rating=3, thumbnail_status='done')
    _seed_row(table, 'lib-W', 'c.jpg', rating=1, processing_state='deleted')
    storage_utils.mark_wave_members_dirty('lib-W', ['b.jpg', 'c.jpg', 'd.jpg'])

    assert storage_utils.wave_rows_index_force_full('lib-W', kind) is False
    fetched = []
    real = table.get_entity
    table.get_entity = lambda partition_key, row_key: (fetched.append(row_key), real(partition_key, row_key))[1]
    refresh('lib-W', source_version='v2', force_full=False)
    assert sorted(fetched) == ['b.jpg', 'c.jpg', 'd.jpg']  # a.jpg was carried over, not re-read
    merged = _stored_rows(kind, 'lib-W')
    manifest = (storage_utils._load_sort_index_manifest if kind == 'sort'
                else storage_utils._load_access_index_manifest)('lib-W')
    assert manifest['incrementalStreak'] == 1
    assert not storage_utils._get_dirty_search_index_filenames('lib-W', kind)  # acknowledged

    table.get_entity = real
    refresh('lib-W', source_version='v3', force_full=True)
    assert _stored_rows(kind, 'lib-W') == merged
    full_manifest = (storage_utils._load_sort_index_manifest if kind == 'sort'
                     else storage_utils._load_access_index_manifest)('lib-W')
    assert 'incrementalStreak' not in full_manifest


def test_wave_publish_stays_full_when_disabled_empty_or_streak_capped(sort_ctx, monkeypatch):
    table, _, _ = sort_ctx
    _seed_row(table, 'lib-W', 'a.jpg', rating=1)
    storage_utils.refresh_user_sort_index('lib-W', source_version='v1', force_full=True)
    storage_utils._mark_search_index_dirty_filenames('lib-W', ['a.jpg'], kinds=('sort',))

    assert storage_utils.wave_rows_index_force_full('lib-W', 'sort') is True  # flag off by default
    monkeypatch.setattr(storage_utils, 'WAVE_INCREMENTAL_PUBLISH', True)
    assert storage_utils.wave_rows_index_force_full('lib-W', 'sort') is False
    assert storage_utils.wave_rows_index_force_full('lib-W', 'access') is True  # no access artifact yet
    assert storage_utils.wave_rows_index_force_full('lib-X', 'sort') is True  # no artifact / nothing dirty

    monkeypatch.setattr(storage_utils, 'WAVE_INCREMENTAL_MAX_STREAK', 2)
    for version in ('v2', 'v3'):
        storage_utils._mark_search_index_dirty_filenames('lib-W', ['a.jpg'], kinds=('sort',))
        assert storage_utils.wave_rows_index_force_full('lib-W', 'sort') is False
        storage_utils.refresh_user_sort_index('lib-W', source_version=version, force_full=False)
    storage_utils._mark_search_index_dirty_filenames('lib-W', ['a.jpg'], kinds=('sort',))
    assert storage_utils.wave_rows_index_force_full('lib-W', 'sort') is True  # streak reached the cap


def test_mark_wave_members_dirty_is_durable_and_off_by_default(sort_ctx, monkeypatch):
    _, dirty_table, _ = sort_ctx
    storage_utils.mark_wave_members_dirty('lib-W', ['a.jpg'])
    assert not dirty_table.rows
    monkeypatch.setattr(storage_utils, 'WAVE_INCREMENTAL_PUBLISH', True)
    storage_utils.mark_wave_members_dirty('lib-W', ['a.jpg'])
    assert storage_utils._get_dirty_search_index_filenames('lib-W', 'sort') == {'a.jpg'}
    assert storage_utils._get_dirty_search_index_filenames('lib-W', 'access') == {'a.jpg'}
