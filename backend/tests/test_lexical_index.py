"""Unit tests for the lexical search index (storage_utils.get_user_lexical_index
and friends), added to fix /photos/search timing out on large libraries.

search_photos() used to read every request via _cached_metadata_rows_for_user,
a full unprojected Azure Table scan of the user's whole metadata partition
(measured at 60-75s for a 36,633-row library live in QA -- see
[[universal-preview-tier-and-fr-button]]-adjacent investigation). This mirrors
the existing vector-index blob-cache architecture (get_user_vector_index) for
the lexical/location/people/date half of search: a per-user blob, lazily
rebuilt only when a write marks it dirty, holding every row field except the
two large, redundant, unused-by-search embedding arrays.
"""
from __future__ import annotations

import gzip
import json
import threading
import time
from types import SimpleNamespace

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
import pytest

import app
from routes.photos import search_photos
import storage_utils
from tests.fakes import FakeTable


class _FakeBlob:
    def __init__(self, store: dict, key: str) -> None:
        self._store = store
        self._key = key

    def get_blob_properties(self):
        if self._key not in self._store:
            raise ResourceNotFoundError(self._key)
        data = self._store[self._key]
        return SimpleNamespace(size=len(data), etag=str(hash(data)))

    def _check(self, options):
        if 'etag' in options:
            assert options['match_condition'] == MatchConditions.IfNotModified
            if options['etag'] != self.get_blob_properties().etag:
                raise ResourceModifiedError('CAS conflict')

    def upload_blob(self, data, overwrite=True, content_settings=None, **options):
        self._check(options)
        if not overwrite and self._key in self._store:
            raise ResourceExistsError(self._key)
        self._store[self._key] = data

    def download_blob(self, **options):
        self._check(options)
        self.get_blob_properties()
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
    row = {'PartitionKey': user_id, 'RowKey': filename, 'processing_complete': True, **overrides}
    table.upsert_entity(row)


@pytest.fixture
def lexical_ctx(monkeypatch):
    import search_db
    # Lexical tests do not exercise SQLite's independent storage setup.
    monkeypatch.setattr(search_db, 'write_for_snapshot', lambda *args: True)
    table = FakeTable()
    blob_service = _FakeBlobServiceClient()
    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', table)
    monkeypatch.setitem(storage_utils._CTX, 'blob_service_client', blob_service)
    monkeypatch.setitem(storage_utils._CTX, 'blob_lexical_index_container', 'lexical-index')
    yield table, blob_service


# --- _build_user_lexical_index_snapshot -------------------------------------

def test_build_snapshot_excludes_embedding_fields_keeps_others(lexical_ctx):
    table, _ = lexical_ctx
    _seed_row(
        table, 'lib-A', 'photo.jpg',
        tags='["dog"]', caption='a dog', photoEmbedding='[0.1, 0.2]',
        semanticEmbedding='[0.3, 0.4]', photoEmbeddingVersion='v1',
    )

    snapshot = storage_utils._build_user_lexical_index_snapshot('lib-A', 'v1')

    assert snapshot is not None
    assert len(snapshot.rows) == 1
    row = snapshot.rows[0]
    assert 'photoEmbedding' not in row
    assert 'semanticEmbedding' not in row
    assert row['tags'] == '["dog"]'
    assert row['caption'] == 'a dog'
    assert row['photoEmbeddingVersion'] == 'v1'  # small version string, not the array itself -- kept


def test_build_snapshot_excludes_photos_still_processing(lexical_ctx):
    """A photo mid-upload/processing has no OCR text/tags/faces yet -- indexing
    it would just add an empty entry that gets marked dirty again (and
    re-fetched) the moment each remaining step lands. See
    _photo_processing_complete/its write-time callers."""
    table, _ = lexical_ctx
    _seed_row(table, 'lib-A', 'done.jpg', tags='["dog"]')
    _seed_row(table, 'lib-A', 'still-processing.jpg', tags='[]', processing_complete=False)
    table.rows[('lib-A', 'never-stamped.jpg')] = {'PartitionKey': 'lib-A', 'RowKey': 'never-stamped.jpg', 'tags': '[]'}

    snapshot = storage_utils._build_user_lexical_index_snapshot('lib-A', 'v1')

    assert [row['RowKey'] for row in snapshot.rows] == ['done.jpg']


def test_build_snapshot_skips_rows_without_a_filename(lexical_ctx):
    table, _ = lexical_ctx
    table.rows[('lib-A', '')] = {'PartitionKey': 'lib-A', 'RowKey': ''}
    _seed_row(table, 'lib-A', 'real.jpg', tags='[]')

    snapshot = storage_utils._build_user_lexical_index_snapshot('lib-A', 'v1')

    assert [row['RowKey'] for row in snapshot.rows] == ['real.jpg']


def test_build_snapshot_returns_none_when_table_unconfigured(monkeypatch):
    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', None)
    assert storage_utils._build_user_lexical_index_snapshot('lib-A', 'v1') is None


def test_build_snapshot_returns_none_on_query_exception_not_empty_rows(monkeypatch):
    """A transient query failure must not be persisted as an empty library --
    refresh_user_lexical_index would otherwise happily overwrite a previously
    good index with a dirty:false empty one."""
    class _BoomTable:
        def query_entities(self, filter_str):
            raise RuntimeError('table storage hiccup')

    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', _BoomTable())
    assert storage_utils._build_user_lexical_index_snapshot('lib-A', 'v1') is None


# --- serialize / deserialize round trip -------------------------------------

def test_serialize_round_trip_via_gzip_json():
    snapshot = storage_utils.LexicalIndexSnapshot(
        user_id='lib-A', source_version='v1', schema_version='v1',
        updated_at='v1', rows=[{'RowKey': 'a.jpg', 'tags': '["cat"]'}],
    )

    raw = storage_utils._serialize_lexical_index(snapshot)
    parsed = json.loads(gzip.decompress(raw).decode('utf-8'))

    assert parsed['sourceVersion'] == 'v1'
    assert parsed['schemaVersion'] == 'v1'
    assert parsed['rows'] == [{'RowKey': 'a.jpg', 'tags': '["cat"]'}]


def test_refresh_then_get_round_trips_through_the_fake_blob_service(lexical_ctx):
    table, _ = lexical_ctx
    _seed_row(table, 'lib-B', 'a.jpg', tags='["cat"]', photoEmbedding='[1.0]')

    refreshed = storage_utils.refresh_user_lexical_index('lib-B', source_version='v1')
    assert refreshed is not None
    storage_utils.invalidate_user_lexical_index_cache('lib-B')  # force the blob path, not the in-memory cache

    result = storage_utils.get_user_lexical_index('lib-B', allow_refresh=False)

    assert result is not None
    assert len(result['rows']) == 1
    assert result['rows'][0]['RowKey'] == 'a.jpg'
    assert 'photoEmbedding' not in result['rows'][0]


def test_get_user_lexical_index_returns_none_without_refresh_when_never_built(lexical_ctx):
    assert storage_utils.get_user_lexical_index('lib-never-built', allow_refresh=False) is None


def test_get_user_lexical_index_builds_on_first_call_with_allow_refresh(lexical_ctx):
    table, _ = lexical_ctx
    _seed_row(table, 'lib-C', 'a.jpg', tags='[]')

    result = storage_utils.get_user_lexical_index('lib-C', allow_refresh=True)

    assert result is not None
    assert [row['RowKey'] for row in result['rows']] == ['a.jpg']


def test_get_user_lexical_index_returned_rows_are_a_copy_not_the_shared_cache(lexical_ctx):
    table, _ = lexical_ctx
    _seed_row(table, 'lib-D', 'a.jpg', tags='[]')

    first = storage_utils.get_user_lexical_index('lib-D', allow_refresh=True)
    first['rows'][0]['tags'] = 'mutated'
    second = storage_utils.get_user_lexical_index('lib-D', allow_refresh=True)

    assert second['rows'][0]['tags'] == '[]'


def test_touch_marks_dirty_and_serves_stale_while_rebuilding_in_background(lexical_ctx):
    """A dirty index must not block the caller on a synchronous full rebuild
    (that was the 504-on-/photos/search-index bug): the read serves the last
    good snapshot immediately and the rebuild happens off-thread."""
    table, _ = lexical_ctx
    _seed_row(table, 'lib-E', 'a.jpg', tags='[]')
    storage_utils.get_user_lexical_index('lib-E', allow_refresh=True)

    _seed_row(table, 'lib-E', 'b.jpg', tags='[]')  # library changed
    storage_utils.touch_user_lexical_index_state('lib-E')

    immediate = storage_utils.get_user_lexical_index('lib-E', allow_refresh=True)
    assert sorted(row['RowKey'] for row in immediate['rows']) == ['a.jpg']

    # _rebuild_lexical_index_in_background's lock is only held long enough to
    # coalesce a *second* concurrent kick-off -- acquire_and_track releases it
    # on the calling thread's `with` exit, right after the worker thread is
    # *started*, not when that thread finishes. Polling the lock therefore
    # only proves a rebuild was launched, not that it completed; poll the
    # actual observable outcome instead.
    for _ in range(50):
        result = storage_utils.get_user_lexical_index('lib-E', allow_refresh=True)
        if sorted(row['RowKey'] for row in result['rows']) == ['a.jpg', 'b.jpg']:
            break
        time.sleep(0.05)
    else:
        pytest.fail('background lexical index rebuild never completed')


def test_touch_user_lexical_index_state_is_a_safe_noop_without_blob_client(monkeypatch):
    monkeypatch.setitem(storage_utils._CTX, 'blob_service_client', object())
    # Must not raise even though the dummy object() has no get_blob_client.
    version = storage_utils.touch_user_lexical_index_state('lib-F')
    assert version  # still returns a source_version string


# --- touch_user_search_indexes_state consolidation --------------------------

def test_touch_user_search_indexes_state_touches_both_indexes(monkeypatch):
    calls = []
    monkeypatch.setattr(storage_utils, 'touch_user_vector_index_state', lambda *a, **k: calls.append(('vector', a, k)))
    monkeypatch.setattr(storage_utils, 'touch_user_lexical_index_state', lambda *a, **k: calls.append(('lexical', a, k)))

    storage_utils.touch_user_search_indexes_state('lib-G')

    kinds = {c[0] for c in calls}
    assert kinds == {'vector', 'lexical'}


def test_metadata_updates_affect_search_indexes_includes_processing_metadata():
    """Regression pin: the two hand-copied field lists (storage_utils vs. the
    old inline copy in app.py's _update_metadata_entity_fields) had already
    drifted -- app.py's copy was missing 'processing_metadata'. Now there is
    exactly one canonical gate; this pins its actual field set."""
    assert storage_utils.metadata_updates_affect_search_indexes({'processing_metadata': '{}'}) is True
    assert storage_utils.metadata_updates_affect_search_indexes({'rating': 5}) is False
    assert storage_utils.metadata_updates_affect_search_indexes({}) is False


# --- coalescing: concurrent rebuilds for the same user share one build -----

def test_get_user_lexical_index_coalesces_concurrent_rebuilds(monkeypatch, lexical_ctx):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def fake_build(user_id, source_version):
        calls.append(source_version)
        entered.set()
        release.wait(timeout=5)
        return storage_utils.LexicalIndexSnapshot(
            user_id=user_id, source_version=source_version,
            schema_version=storage_utils._LEXICAL_INDEX_SCHEMA_VERSION,
            updated_at=source_version, rows=[],
        )

    monkeypatch.setattr(storage_utils, '_build_user_lexical_index_snapshot', fake_build)

    results = []

    def call():
        results.append(storage_utils.get_user_lexical_index('lib-H', allow_refresh=True))

    t1 = threading.Thread(target=call)
    t1.start()
    assert entered.wait(timeout=5), 't1 never entered the expensive build'

    t2 = threading.Thread(target=call)
    t2.start()
    t2.join(timeout=0.2)  # t2 should be blocked on the per-user lock, not finished
    assert t2.is_alive()

    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(calls) == 1
    assert all(r is not None for r in results)


def test_get_user_lexical_index_never_blocks_once_a_stale_snapshot_exists(monkeypatch, lexical_ctx):
    """Regression pin for the 504 fix: once a snapshot has ever been built for
    a user, a subsequent dirty/stale read must return immediately (serving
    the stale snapshot) no matter how slow the real rebuild is -- the rebuild
    happens on a background thread, never inline in the caller."""
    table, _ = lexical_ctx
    _seed_row(table, 'lib-I', 'a.jpg', tags='[]')
    storage_utils.get_user_lexical_index('lib-I', allow_refresh=True)  # cold-start build, synchronous
    storage_utils.touch_user_lexical_index_state('lib-I')

    entered = threading.Event()
    release = threading.Event()

    def slow_build(user_id, source_version):
        entered.set()
        release.wait(timeout=5)
        return storage_utils.LexicalIndexSnapshot(
            user_id=user_id, source_version=source_version,
            schema_version=storage_utils._LEXICAL_INDEX_SCHEMA_VERSION,
            updated_at=source_version, rows=[{'RowKey': 'b.jpg'}],
        )

    monkeypatch.setattr(storage_utils, '_build_user_lexical_index_snapshot', slow_build)

    start = time.monotonic()
    result = storage_utils.get_user_lexical_index('lib-I', allow_refresh=True)
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, f'get_user_lexical_index blocked for {elapsed:.2f}s on a warm-but-dirty index'
    assert [row['RowKey'] for row in result['rows']] == ['a.jpg']  # stale snapshot, served immediately
    assert entered.wait(timeout=5), 'background rebuild never started'

    # Let the slow rebuild finish and the lock release before monkeypatch
    # teardown, so nothing leaks into later tests.
    release.set()
    lock = storage_utils._LEXICAL_INDEX_REBUILD_LOCKS.lock_for('lib-I')
    for _ in range(50):
        if lock.acquire(blocking=False):
            lock.release()
            break
        time.sleep(0.05)
    else:
        pytest.fail('background lexical index rebuild never completed')


# --- allow_sync_build=False: non-blocking cold path --------------------------
# Same fix as the sort index (see test_sort_index.py): a route that only
# hands out a SAS URL, with a frontend that already degrades gracefully when
# the index isn't ready, has nothing to gain from blocking ~60-75s on a cold
# full-library build.

def test_get_user_lexical_index_cold_non_blocking_returns_none_then_builds_in_background(lexical_ctx):
    table, _ = lexical_ctx
    _seed_row(table, 'lib-cold', 'a.jpg', tags='[]')

    result = storage_utils.get_user_lexical_index('lib-cold', allow_refresh=True, allow_sync_build=False)
    assert result is None  # did NOT block on a synchronous build

    # See test_touch_marks_dirty_and_serves_stale_while_rebuilding_in_background:
    # the rebuild lock is released as soon as the background thread is
    # started, not when it finishes -- poll the actual outcome instead.
    for _ in range(50):
        built = storage_utils.get_user_lexical_index('lib-cold', allow_refresh=False)
        if built is not None:
            break
        time.sleep(0.05)
    else:
        pytest.fail('background lexical index build never completed')
    assert [row['RowKey'] for row in built['rows']] == ['a.jpg']


def test_get_user_lexical_index_cold_sync_build_default_still_builds_inline(lexical_ctx):
    """Backward-compat pin: search_photos (and any other internal caller)
    keeps the default allow_sync_build=True and gets a synchronous cold
    build -- it needs real rows to answer the query now, and a sync build
    here produces a durable, reusable index rather than a one-off scan."""
    table, _ = lexical_ctx
    _seed_row(table, 'lib-sync', 'a.jpg', tags='[]')

    result = storage_utils.get_user_lexical_index('lib-sync', allow_refresh=True)
    assert result is not None
    assert [row['RowKey'] for row in result['rows']] == ['a.jpg']


# --- search_photos fallback --------------------------------------------------

def _fallback_row(filename: str) -> dict:
    return {
        'RowKey': filename,
        'PartitionKey': 'owner',
        'tags': '[]',
        'objects': '[]',
        'peopleIds': '[]',
        'peopleNames': '[]',
        'exifData': '{}',
        'processing_metadata': '{}',
    }


@pytest.fixture
def search_route_ctx(monkeypatch):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('owner', None))
    monkeypatch.setattr(app, 'person_table_client', None)  # _load_people_name_index short-circuits
    monkeypatch.setattr(app.vision_utils, 'encode_text_embedding', lambda text: [])
    monkeypatch.setattr(app, 'vector_search_candidates', lambda *a, **k: [])











# --- _cached_metadata_list_rows_for_user (gallery list/timeline/access-batch/filter) ----
#
# 2026-09-17 fix: these narrow-column reads (list_photos, photos_timeline,
# photo_access_url_batch, photos_filter all funnel through this one function)
# used to go straight to a live, uncached-on-cold-start Table scan
# (_metadata_list_scan_cache), which live logs showed taking ~19-20s on a
# 36,633-row library. Every fresh replica after a restart/scale-from-zero
# paid that cost on its first gallery request, which was implicated in a
# ContainerBackOff crash loop during a sustained overnight upload. This mirrors
# search_photos's existing lexical-index-first pattern above.


def test_serialization_memory_does_not_multiply_when_one_row_has_an_emoji():
    """One whole-payload dump stored the str 4 bytes per character for a single emoji and OOM-killed
    the index worker."""
    import tracemalloc
    filler = 'x' * 20000
    rows = [{'RowKey': f'{i}.jpg', 'faces': filler + str(i)} for i in range(500)]
    rows[3]['caption'] = 'party \U0001F600 新\n"quoted"'
    snapshot = storage_utils.LexicalIndexSnapshot(
        user_id='lib-A', source_version='v1', schema_version='s', updated_at='v1', rows=rows)

    tracemalloc.start()
    payload = storage_utils._serialize_lexical_index(snapshot)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    raw = gzip.decompress(payload)
    assert peak < len(raw) / 4  # about 10 MB of rows; the old single dump peaked above 5x that
    assert json.loads(raw) == {'userId': 'lib-A', 'sourceVersion': 'v1', 'schemaVersion': 's',
                               'updatedAt': 'v1', 'rowCount': 500, 'rows': rows}
