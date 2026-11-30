"""Gallery pages from the library database's tile rows (page_rows.py, search_db rows.page_json)."""
from __future__ import annotations

import json

import pytest

import app
import page_rows
import recent_writes
import search_db
from routes.photos import list_photos


def _row(name, **extra):
    row = {
        'PartitionKey': 'owner', 'RowKey': name, 'anonymousImageId': f'anon-{name}', 'size': '1234',
        'uploadDate': '2024-05-01T10:00:00+00:00', 'rating': '3', 'likes': '1', 'likedBy': '["owner"]',
        'tags': '["beach","sea"]', 'faceCount': '1', 'peopleIds': '["p1"]', 'rotation': '90', 'exifCount': '9',
        'exifData': json.dumps({'Model': 'Cam', 'DateTimeOriginal': '2019:07:04 10:00:00', 'ExifImageWidth': '4000',
                                'ExifImageHeight': '3000', 'MakerNote': 'x' * 500, 'Software': 'y' * 200}),
        'locationCity': 'Malmö', 'locationCountry': 'Sweden', 'latitude': '55.6', 'longitude': '13.0',
        'preview_status': 'done', 'thumbnail_status': 'done', 'exif_status': 'done', 'ocr_status': 'no_data',
        'face_status': 'done', 'ai_vision_status': 'done', 'map_detection_status': 'done',
        'processing_metadata': json.dumps({'client_face': {'detectionSource': 'ml', 'faceDiagnostics': {'big': 'z' * 900}},
                                           'client_thumbnail': {'rotationDegrees': 270, 'debug': 'q' * 300},
                                           'client_ai_vision': {'predictions': [{'label': 'sea', 'score': 0.9}] * 20}}),
        'tagMetadata': json.dumps([{'tag': 'beach', 'source': 'user', 'conf': 0.2}, {'tag': 'sea', 'source': 'auto', 'conf': 0.9}]),
        'ocrText': 'long text ' * 200,
    }
    row.update(extra)
    return row


def _summary(row, direct=False):
    with app.app.test_request_context('/'):
        app.g.direct_media = direct
        out = app._build_photo_summary('owner', row['RowKey'], row, include_props=True, head_missing=False, pid_to_name={'p1': 'Ann'})
    out.pop('url', None)
    out.pop('thumbnailUrl', None)
    return out


def test_tile_row_builds_the_same_summary_as_the_full_row():
    row = _row('a.jpg')
    blob = page_rows.encode(row)
    tile = page_rows.decode(blob, 'owner', 'a.jpg')
    assert _summary(tile) == _summary(row)
    assert len(json.dumps(tile)) < len(json.dumps(row)) / 3     # the bulky fields are cut
    assert len(blob) < 700                                       # about 0.6 KB per photo in the database file


def test_tile_row_keeps_protected_tags_and_processing_reasons():
    row = _row('b.jpg', face_status='failed',
               processing_metadata=json.dumps({'client_face': {'faceFailureStage': 'detect', 'extra': 'x'}}))
    tile = page_rows.decode(page_rows.encode(row), 'owner', 'b.jpg')
    assert _summary(tile)['processing']['reasons'] == {'face': 'detect'}
    assert _summary(tile) == _summary(row)


@pytest.mark.parametrize('extra', [
    {'processing_lease_owner': 'ipworker-1'}, {'thumbnail_status': 'pending'}, {'ocr_status': ''},
])
def test_a_row_still_being_processed_has_no_tile_row(extra):
    assert page_rows.encode(_row('c.jpg', **extra)) is None


def test_database_stores_and_returns_tile_rows(tmp_path):
    rows = [_row('a.jpg'), _row('b.jpg', thumbnail_status='pending')]
    path = str(tmp_path / 'lib.sqlite')
    search_db.build_database(rows, path)
    db = search_db.SearchDatabase(path)
    tiles = db.tile_rows(['a.jpg', 'b.jpg', 'missing.jpg'], 'owner')
    assert set(tiles) == {'a.jpg'}
    assert _summary(tiles['a.jpg']) == _summary(rows[0])


def test_delta_upserts_carry_tile_rows(tmp_path):
    path = str(tmp_path / 'lib.sqlite')
    search_db.build_database([_row('a.jpg')], path)
    db = search_db.SearchDatabase(path)
    record = search_db.row_record(_row('n.jpg', rating='5'))
    assert isinstance(record['page_json'], str)              # JSON-safe for the delta blob
    json.dumps(record)
    db.apply_delta({'seq': 1, 'upserts': [record], 'deletes': ['a.jpg']})
    assert set(db.tile_rows(['a.jpg', 'n.jpg'], 'owner')) == {'n.jpg'}


def test_recent_writes_are_remembered_and_expire(monkeypatch):
    monkeypatch.setattr(recent_writes, '_written', {})
    recent_writes.note_call('update_entity', ({'PartitionKey': 'u', 'RowKey': 'a.jpg'},), {})
    recent_writes.note_call('delete_entity', (), {'partition_key': 'u', 'row_key': 'b.jpg'})
    recent_writes.note_call('submit_transaction', ([('update', {'PartitionKey': 'u', 'RowKey': 'c.jpg'}, {})],), {})
    assert recent_writes.recent('u', ['a.jpg', 'b.jpg', 'c.jpg', 'd.jpg']) == {'a.jpg', 'b.jpg', 'c.jpg'}
    assert recent_writes.recent('other', ['a.jpg']) == set()
    monkeypatch.setattr(recent_writes, 'RECENT_WRITE_SECONDS', -1)
    assert recent_writes.recent('u', ['a.jpg']) == set()


# --- the route ----------------------------------------------------------------------

@pytest.fixture
def wired(monkeypatch, tmp_path):
    rows = [_row('a.jpg'), _row('b.jpg'), _row('c.jpg', thumbnail_status='pending'), _row('d.jpg', size='')]
    path = str(tmp_path / 'lib.sqlite')
    search_db.build_database(rows, path)
    db = search_db.SearchDatabase(path)
    live_reads = []
    by_name = {r['RowKey']: r for r in rows}

    def entities(user_id, names, *a, **k):
        live_reads.extend(names)
        return {n: by_name.get(n) for n in names}

    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('owner', None))
    monkeypatch.setattr(app, '_open_library_db', lambda uid: db)
    monkeypatch.setattr(app, '_load_people_name_index', lambda uid: ({'p1': 'Ann'}, {}))
    monkeypatch.setattr(app, '_get_metadata_entities', entities)
    monkeypatch.setattr(app, '_update_metadata_entity_fields', lambda *a, **k: None)
    monkeypatch.setattr(app, 'get_media_properties', lambda *a, **k: {'size': 1})
    monkeypatch.setattr(recent_writes, '_written', {})
    return live_reads


def _page(**query):
    with app.app.test_request_context('/api/photos', query_string={'sort': 'name', **query}):
        return list_photos().get_json()


def test_flag_off_reads_every_row_from_the_table(wired, monkeypatch):
    monkeypatch.setattr(app, 'GALLERY_PAGES_FROM_DB', False)
    _page()
    assert sorted(wired) == ['a.jpg', 'b.jpg', 'c.jpg', 'd.jpg']


def test_flag_on_reads_only_unsettled_unrecent_and_unbackfilled_rows(wired, monkeypatch):
    monkeypatch.setattr(app, 'GALLERY_PAGES_FROM_DB', True)
    recent_writes.mark('owner', 'b.jpg')
    body = _page()
    assert sorted(wired) == ['b.jpg', 'c.jpg', 'd.jpg']        # a.jpg alone came from the database
    assert {p['filename'] for p in body['photos']} == {'a.jpg', 'b.jpg', 'c.jpg', 'd.jpg'}


def test_page_is_identical_with_and_without_tile_rows(wired, monkeypatch):
    monkeypatch.setattr(app, 'GALLERY_PAGES_FROM_DB', False)
    off = _page()
    monkeypatch.setattr(app, 'GALLERY_PAGES_FROM_DB', True)
    on = _page()
    strip = lambda page: [{k: v for k, v in p.items() if k not in ('url', 'thumbnailUrl')} for p in page['photos']]
    assert strip(on) == strip(off) and on['total'] == off['total']


def test_artifact_pointers_are_stored_compactly_and_rebuild_exactly():
    from processing_artifacts import derivative_blob, published_name
    import grid_images
    sha = 'ab' * 32
    receipt = {'schemaVersion': 1, 'kind': 'thumbnail', 'library': 'owner', 'photoId': 'anon-a.jpg', 'revision': 'r1',
               'sha256': sha, 'blob': published_name('owner', 'anon-a.jpg', 'r1', 'thumbnail', sha),
               'attempt': 'x', 'etag': '"e"', 'width': 120, 'height': 90, 'size': 2354}
    grid = {'v': 1, 'blob': grid_images.blob_name('anon-a.jpg'), 'w': 640, 'h': 480, 'bytes': 1, 'src': 'derived/x.jpg'}
    row = _row('a.jpg', thumbnailArtifact=json.dumps(receipt), gridImage=json.dumps(grid))
    tile = page_rows.decode(page_rows.encode(row), 'owner', 'a.jpg')
    assert derivative_blob(tile, 'thumbnail', None) == receipt['blob']
    assert grid_images.served_blob(tile) == grid_images.served_blob(row) == grid['blob']
    assert _summary(tile, direct=True) == _summary(row, direct=True)


def test_a_pointer_that_does_not_rebuild_is_kept_verbatim_and_a_foreign_grid_record_is_dropped():
    import grid_images
    bad = json.dumps({'schemaVersion': 1, 'kind': 'thumbnail', 'library': 'owner', 'photoId': 'anon-a.jpg',
                      'revision': 'r1', 'sha256': 'cd' * 32, 'blob': 'derived/v1/not/the/name.jpg'})
    foreign = json.dumps({'v': 1, 'blob': 'grid/someone-else.webp'})
    row = _row('a.jpg', thumbnailArtifact=bad, gridImage=foreign)
    tile = page_rows.decode(page_rows.encode(row), 'owner', 'a.jpg')
    assert tile['thumbnailArtifact'] == bad and 'gridImage' not in tile
    assert grid_images.served_blob(tile) == grid_images.served_blob(row) == ''


def _search(query):
    from routes.photos import search_photos
    with app.app.test_request_context(f'/photos/search?q={query}'):
        response = search_photos()
    return response.get_json() if hasattr(response, 'get_json') else response[0].get_json()


def test_search_results_use_tile_rows_and_are_identical(wired, monkeypatch):
    db = app._open_library_db('owner')
    monkeypatch.setattr(search_db, 'open_database', lambda uid, **k: db)
    monkeypatch.setattr(app, '_expand_tokens_with_tag_embeddings', lambda tokens, uid: None)
    monkeypatch.setattr(app, 'GALLERY_PAGES_FROM_DB', False)
    off = _search('beach')
    reads_off = sorted(wired)
    wired.clear()
    monkeypatch.setattr(app, 'GALLERY_PAGES_FROM_DB', True)
    on = _search('beach')
    strip = lambda page: [{k: v for k, v in p.items() if k not in ('url', 'thumbnailUrl')} for p in page['photos']]
    assert off['photos'] and strip(on) == strip(off) and on['total'] == off['total']
    assert sorted(wired) == ['c.jpg', 'd.jpg'] and len(reads_off) == 4     # only unsettled / unbackfilled rows read live
