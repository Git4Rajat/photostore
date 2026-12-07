"""Merging people: faces move, source clusters go, and a batch costs one face-table scan, not one per pair."""
import json

import app
from tests.fakes import FakeTable


class _Faces(FakeTable):
    def __init__(self):
        super().__init__()
        self.scans = 0

    def query_entities(self, filter_str, select=None, **kw):
        self.scans += 1
        return super().query_entities(filter_str, select=select, **kw)


def _world(monkeypatch):
    persons, faces, merges = FakeTable(), _Faces(), FakeTable()
    for pid, name, fids in (('A', 'Asha', ['f1']), ('B', '', ['f2', 'f3']), ('C', '', ['f4']), ('D', '', ['f5', 'f6'])):
        persons.upsert_entity({'PartitionKey': 'u1', 'RowKey': pid, 'name': name, 'faceIds': json.dumps(fids)})
        for i, fid in enumerate(fids):
            faces.upsert_entity({'PartitionKey': 'u1', 'RowKey': fid, 'filename': f'{fid}.jpg', 'personId': pid,
                                 'confidence': 0.5, 'rejected': False})
    monkeypatch.setattr(app, 'person_table_client', persons)
    monkeypatch.setattr(app, 'face_table_client', faces)
    monkeypatch.setattr(app, 'merge_table_client', merges)
    monkeypatch.setattr(app, 'person_members_table_client', None)
    monkeypatch.setattr(app, 'upload_file_to_blob', lambda *a, **k: None)
    monkeypatch.setattr(app, '_update_person_rep_embedding', lambda *a, **k: [])
    monkeypatch.setattr(app, '_rebuild_metadata_faces_for_filenames', lambda uid, names, **k: {'files': list(names)})
    monkeypatch.setattr(app, '_update_person_entity',
                        lambda uid, pid, updates: persons.upsert_entity({**persons.get_entity(uid, pid), **updates}) or True)
    app._face_summary_scan_cache.invalidate('u1')
    return persons, faces


def test_merge_moves_faces_and_deletes_the_source_cluster(monkeypatch):
    persons, faces = _world(monkeypatch)
    result = app._merge_persons_core('u1', 'A', ['B'])
    assert result and result['mergeId']
    assert ('u1', 'B') not in persons.rows
    assert {faces.get_entity('u1', f)['personId'] for f in ('f1', 'f2', 'f3')} == {'A'}
    assert set(json.loads(persons.get_entity('u1', 'A')['faceIds'])) == {'f1', 'f2', 'f3'}
    assert faces.get_entity('u1', 'f2')['confirmedByUser'] is True


def test_merging_a_named_person_into_an_empty_named_cluster_keeps_the_name(monkeypatch):
    # The FAISS assigner leaves unnamed clusters with an empty name; merging into one must not drop "Asha".
    persons, faces = _world(monkeypatch)
    app._merge_persons_core('u1', 'B', ['A'])
    assert persons.get_entity('u1', 'B')['name'] == 'Asha'
    assert {faces.get_entity('u1', f)['personId'] for f in ('f1', 'f2', 'f3')} == {'B'}


def test_a_batch_of_merges_scans_the_face_table_once(monkeypatch):
    persons, faces = _world(monkeypatch)
    snapshot = app._load_user_face_summary_by_id('u1')       # the batch route loads one snapshot for all its pairs
    app._merge_persons_core('u1', 'A', ['B'], face_summary=snapshot)
    app._merge_persons_core('u1', 'A', ['C'], face_summary=snapshot)
    app._merge_persons_core('u1', 'A', ['D'], face_summary=snapshot)
    assert faces.scans == 1          # was one full scan per pair
    assert set(json.loads(persons.get_entity('u1', 'A')['faceIds'])) == {'f1', 'f2', 'f3', 'f4', 'f5', 'f6'}


def test_a_single_merge_asks_the_table_only_for_the_sources_faces(monkeypatch):
    persons, faces = _world(monkeypatch)
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda *a: True)
    filters = []
    real = faces.query_entities
    monkeypatch.setattr(faces, 'query_entities', lambda f, select=None, **k: filters.append((f, select)) or real(f, select=select, **k))
    app._merge_persons_core('u1', 'A', ['B', 'C'])
    assert len(filters) == 1
    assert "personId eq 'B'" in filters[0][0] and "personId eq 'C'" in filters[0][0] and filters[0][1] == ['RowKey', 'personId']
    assert {faces.get_entity('u1', f)['personId'] for f in ('f1', 'f2', 'f3', 'f4')} == {'A'}


def test_unknown_base_person_returns_none(monkeypatch):
    _world(monkeypatch)
    assert app._merge_persons_core('u1', 'missing', ['B']) is None


def test_batch_route_passes_one_snapshot_so_cache_invalidation_cannot_force_rescans(monkeypatch):
    from routes import people
    persons, faces = _world(monkeypatch)
    # production wraps the face table so any write drops the cache; emulate that here
    real_upsert = faces.upsert_entity
    faces.upsert_entity = lambda e: (real_upsert(e), app._face_summary_scan_cache.invalidate('u1'))[0]
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_people_features_available', lambda: True)
    monkeypatch.setattr(app, '_person_is_named', lambda uid, pid: False)
    body = {'merges': [{'targetPersonId': 'A', 'mergeIds': ['B']}, {'targetPersonId': 'A', 'mergeIds': ['C']},
                       {'targetPersonId': 'A', 'mergeIds': ['D']}]}
    with app.app.test_request_context('/api/persons/merge/batch', method='POST', json=body):
        payload = people.merge_persons_batch().get_json()
    assert payload['success'] is True
    assert faces.scans == 1


def test_delete_cluster_releases_every_face_and_reports_filenames(monkeypatch):
    persons, faces = _world(monkeypatch)
    result = app._delete_person_cluster('u1', 'B', rebuild_metadata=False)
    assert result['deleted'] is True and result['facesUpdated'] == 2
    assert result['filenames'] == ['f2.jpg', 'f3.jpg']
    assert ('u1', 'B') not in persons.rows
    for fid in ('f2', 'f3'):
        row = faces.get_entity('u1', fid)
        assert row['rejected'] is True and row['rejectedReason'] == 'person_cluster_deleted'


def test_bulk_delete_route_handles_many_clusters_and_unknown_ids(monkeypatch):
    from routes import people
    persons, faces = _world(monkeypatch)
    rebuilds = []
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_people_features_available', lambda: True)
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda *args, **kwargs: rebuilds.append((args, kwargs)))
    with app.app.test_request_context('/api/persons/delete', method='POST', json={'personIds': ['B', 'C', 'B', 'nope']}):
        payload = people.delete_person_clusters().get_json()
    assert sorted(payload['deletedPersonIds'] if 'deletedPersonIds' in payload else payload.get('deleted', [])) == ['B', 'C']
    assert [e['personId'] for e in payload.get('errors', [])] == ['nope']
    assert rebuilds == [(('u1',), {'reason': 'people-delete', 'scope': 'people'})]


def test_single_delete_route_triggers_people_index_rebuild(monkeypatch):
    from routes import people
    _world(monkeypatch)
    rebuilds = []
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_people_features_available', lambda: True)
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda *args, **kwargs: rebuilds.append((args, kwargs)))

    with app.app.test_request_context('/api/persons/B/delete', method='POST'):
        response = people.delete_person_cluster('B')

    assert response.get_json()['success'] is True
    assert rebuilds == [(('u1',), {'reason': 'person-delete', 'scope': 'people'})]


def test_person_detail_pages_faces_best_first_without_per_face_reads(monkeypatch):
    from routes import people
    persons, faces = FakeTable(), _Faces()
    ids = [f'f{i:03d}' for i in range(250)]
    persons.upsert_entity({'PartitionKey': 'u1', 'RowKey': 'P', 'name': 'Asha', 'faceIds': json.dumps(ids)})
    for i, fid in enumerate(ids):
        faces.upsert_entity({'PartitionKey': 'u1', 'RowKey': fid, 'filename': f'{fid}.jpg', 'personId': 'P',
                             'confidence': i / 1000, 'bbox': '{"x":1,"y":2,"width":3,"height":4}', 'imageWidth': 10, 'imageHeight': 10})
    faces.upsert_entity({'PartitionKey': 'u1', 'RowKey': 'rej', 'filename': 'rej.jpg', 'personId': 'P', 'rejected': True, 'confidence': 0.99})
    monkeypatch.setattr(app, 'person_table_client', persons)
    monkeypatch.setattr(app, 'face_table_client', faces)
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_people_features_available', lambda: True)
    monkeypatch.setattr(app, '_face_thumbnail_url', lambda name, uid='': '')
    app._face_summary_scan_cache.invalidate('u1')
    points = []
    real_get = faces.get_entity
    faces.get_entity = lambda partition_key, row_key: (points.append(row_key), real_get(partition_key, row_key))[1]

    def page(offset, limit):
        with app.app.test_request_context(f'/api/persons/P?offset={offset}&limit={limit}'):
            return people.get_person('P').get_json()

    first, second, last = page(0, 100), page(100, 100), page(200, 100)
    assert first['total'] == 250 and first['hasMore'] is True and last['hasMore'] is False
    got = [f['faceId'] for f in first['faces'] + second['faces'] + last['faces']]
    assert len(got) == 250 and len(set(got)) == 250 and 'rej' not in got
    assert first['faces'][0]['faceId'] == 'f249'                               # highest-confidence first
    assert points == []                                                          # no per-face point reads
    with app.app.test_request_context('/api/persons/P'):
        everything = people.get_person('P').get_json()
    assert len(everything['faces']) == 250 and 'hasMore' not in everything


def _record_rewrites(monkeypatch):
    rewritten = []
    monkeypatch.setattr(app, '_rebuild_metadata_faces_for_filenames',
                        lambda uid, names, **k: rewritten.append(sorted(names)) or {'files': list(names)})
    return rewritten


def test_merge_rewrites_only_the_photos_of_the_faces_that_moved(monkeypatch):
    # A already owns f1; absorbing B moves f2 and f3. f1's photo keeps the same person id, so it is not rewritten.
    _world(monkeypatch)
    rewritten = _record_rewrites(monkeypatch)
    app._merge_persons_core('u1', 'A', ['B'])
    assert rewritten == [['f2.jpg', 'f3.jpg']]


def test_merge_that_adopts_a_name_rewrites_every_photo_of_the_survivor(monkeypatch):
    # B is unnamed and takes "Asha" from A, which changes what all of B's photos match in search.
    _world(monkeypatch)
    rewritten = _record_rewrites(monkeypatch)
    app._merge_persons_core('u1', 'B', ['A'])
    assert rewritten == [['f1.jpg', 'f2.jpg', 'f3.jpg']]


def test_in_request_rep_embedding_reuses_the_batch_snapshot(monkeypatch):
    persons, faces = _world(monkeypatch)             # no worker intent can be published here, so the work is done inline
    seen = []
    monkeypatch.setattr(app, '_update_person_rep_embedding', lambda uid, pid, face_summary=None: seen.append(face_summary) or [])
    snapshot = app._load_user_face_summary_by_id('u1')
    app._merge_persons_core('u1', 'A', ['B'], face_summary=snapshot)
    assert len(seen) == 1 and seen[0] is not None
    assert seen[0]['f2']['personId'] == 'A'          # the moved faces are already patched in


def test_the_rewrite_is_left_to_the_worker_when_the_intent_is_recorded(monkeypatch):
    persons, faces = _world(monkeypatch)
    published = []
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda uid, pid, row: published.append((pid, dict(row))) or True)
    monkeypatch.setattr(app, '_update_person_rep_embedding', lambda *a, **k: (_ for _ in ()).throw(AssertionError('in request')))
    monkeypatch.setattr(app, '_rebuild_metadata_faces_for_filenames', lambda *a, **k: (_ for _ in ()).throw(AssertionError('in request')))

    result = app._merge_persons_core('u1', 'A', ['B'])

    assert result['mergeId']
    row = persons.get_entity('u1', 'A')
    assert row['labelPending'] and row['labelMembershipPending'] is True and row['labelRepPending'] is True
    assert set(json.loads(row['labelRewriteFaceIds'])) == {'f2', 'f3'}       # only the moved faces' photos
    assert [pid for pid, _ in published] == ['A']


def test_a_second_merge_before_the_worker_runs_adds_to_the_hint_and_a_full_rewrite_stays_full(monkeypatch):
    persons, faces = _world(monkeypatch)
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda *a: True)
    app._merge_persons_core('u1', 'A', ['B'])
    app._merge_persons_core('u1', 'A', ['C'])
    assert set(json.loads(persons.get_entity('u1', 'A')['labelRewriteFaceIds'])) == {'f2', 'f3', 'f4'}
    app._defer_person_rewrite('u1', 'A')                                       # a full rewrite is owed now
    app._merge_persons_core('u1', 'A', ['D'])
    assert persons.get_entity('u1', 'A')['labelRewriteFaceIds'] == ''          # narrower hints must not shrink it


def test_adopting_a_name_owes_a_full_rewrite(monkeypatch):
    persons, faces = _world(monkeypatch)
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda *a: True)
    app._merge_persons_core('u1', 'B', ['A'])               # B is unnamed and adopts "Asha"
    row = persons.get_entity('u1', 'B')
    assert row['name'] == 'Asha' and row['labelMembershipPending'] is True and row['labelRewriteFaceIds'] == ''


def test_a_huge_hint_is_dropped_so_the_whole_person_is_rewritten(monkeypatch):
    persons, faces = _world(monkeypatch)
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda *a: True)
    app._defer_person_rewrite('u1', 'A', face_ids=[f'f{n}' for n in range(app.PERSON_REWRITE_HINT_MAX_IDS + 1)])
    assert persons.get_entity('u1', 'A')['labelRewriteFaceIds'] == ''
