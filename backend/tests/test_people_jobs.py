"""Queued people jobs: delete many people, remove many faces, merge many suggestion pairs."""
import json

import pytest

import app
import index_events
from tests.fakes import FakeTable


class Queue:
    def __init__(self):
        self.sent = []

    def send_message(self, body):
        self.sent.append(json.loads(body))


@pytest.fixture
def env(monkeypatch):
    store = {}
    table = FakeTable()
    queue = Queue()
    monkeypatch.setattr(app, 'upload_file_to_blob', lambda c, n, d, t=None: store.__setitem__((c, n), d))
    monkeypatch.setattr(app, 'download_file_from_blob', lambda c, n: store[(c, n)])
    monkeypatch.setattr(app, '_delete_blob_if_present', lambda c, n: store.pop((c, n), None))
    monkeypatch.setattr(app, 'jobs_table_client', table)
    monkeypatch.setattr(app, 'library_ops_queue_client', queue)
    monkeypatch.setattr(index_events, 'publish_job', lambda *a: None)
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_people_features_available', lambda: True)
    return table, queue, store


def _post(path, body):
    return app.app.test_client().post(path, json=body)


def test_a_large_people_delete_is_queued(env, monkeypatch):
    _, queue, _ = env
    monkeypatch.setattr(app, 'PEOPLE_DELETE_ASYNC_THRESHOLD', 2)
    monkeypatch.setattr(app, '_delete_persons_now', lambda *a, **k: pytest.fail('must queue'))
    response = _post('/api/persons/delete', {'personIds': ['a', 'b', 'a']})
    assert response.status_code == 202 and response.json['accepted'] == 2
    assert queue.sent[0]['type'] == 'people_delete'


def test_a_small_people_delete_runs_in_the_request(env, monkeypatch):
    monkeypatch.setattr(app, '_delete_persons_now', lambda uid, ids, progress=None: {'success': True, 'deletedPersonIds': list(ids), 'errors': []})
    response = _post('/api/persons/delete', {'personIds': ['a']})
    assert response.status_code == 200 and response.json['deletedPersonIds'] == ['a']


def test_delete_persons_now_counts_failures_and_rebuilds_once(monkeypatch):
    rebuilt = []
    monkeypatch.setattr(app, '_io_pool_map', lambda fn, items, workers=6: [fn(i) for i in items])
    monkeypatch.setattr(app, '_delete_person_cluster',
                        lambda uid, pid, rebuild_metadata=True: {'deleted': pid != 'b', 'facesUpdated': 2, 'filenames': [f'{pid}.jpg']})
    monkeypatch.setattr(app, '_rebuild_metadata_faces_for_filenames', lambda uid, names: rebuilt.append(set(names)) or {})
    monkeypatch.setattr(app, 'mark_people_dirty', lambda *a: None)
    monkeypatch.setattr(app, '_trigger_indexer_rebuild', lambda *a, **k: None)
    monkeypatch.setattr(app, 'BULK_MUTATION_CHUNK_SIZE', 1)
    steps = []
    out = app._delete_persons_now('u1', ['a', 'b', 'c'], progress=lambda d, t: steps.append((d, t)))
    assert out['deletedPersonIds'] == ['a', 'c'] and out['errors'] == [{'personId': 'b', 'error': 'person not found'}]
    assert rebuilt == [{'a.jpg', 'c.jpg'}] and steps == [(1, 3), (2, 3), (3, 3)]


def test_people_delete_job_ends_partial_and_keeps_failed_ids(env, monkeypatch):
    table, queue, store = env
    monkeypatch.setattr(app, '_delete_persons_now', lambda uid, ids, progress=None: {
        'deletedPersonIds': ['a'], 'errors': [{'personId': 'b', 'error': 'person not found'}]})
    out = app._enqueue_people_delete_job('u1', ['a', 'b'])
    msg = queue.sent[0]
    app._run_people_delete_job('u1', msg['jobId'], msg['payloadBlobName'])
    row = table.rows[('u1', out['jobId'])]
    assert row['status'] == 'partial'
    assert json.loads(store[(app.BLOB_MERGE_PAYLOADS_CONTAINER, row['failedItemsBlob'])]) == {'filenames': ['b']}
    assert app._humanize_job(row)['title'] == 'People deleted with errors'


def test_a_large_face_delete_is_queued_and_runs_in_chunks(env, monkeypatch):
    table, queue, _ = env
    monkeypatch.setattr(app, 'FACES_DELETE_ASYNC_THRESHOLD', 2)
    monkeypatch.setattr(app, '_delete_faces_bulk', lambda *a: pytest.fail('must queue'))
    assert _post('/api/faces/delete', {'faceIds': ['f1', 'f2']}).status_code == 202

    monkeypatch.setattr(app, 'FACES_DELETE_CHUNK_SIZE', 1)
    calls = []
    monkeypatch.setattr(app, '_delete_faces_bulk', lambda uid, ids: calls.append(list(ids)) or {
        'deleted': [i for i in ids if i != 'f2'], 'errors': [{'faceId': i, 'error': 'face not found'} for i in ids if i == 'f2'], 'deletedPersonIds': []})
    msg = queue.sent[0]
    app._run_faces_delete_job('u1', msg['jobId'], msg['payloadBlobName'])
    assert calls == [['f1'], ['f2']]
    assert table.rows[('u1', msg['jobId'])]['status'] == 'partial'


def test_a_large_merge_batch_is_queued_and_runs_its_pairs(env, monkeypatch):
    table, queue, _ = env
    monkeypatch.setattr(app, 'PEOPLE_MERGE_BATCH_ASYNC_THRESHOLD', 2)
    monkeypatch.setattr(app, '_merge_persons_batch_now', lambda *a, **k: pytest.fail('must queue'))
    pairs = [{'targetPersonId': 'a', 'mergeIds': ['x']}, {'targetPersonId': 'b', 'mergeIds': ['y']}]
    response = _post('/api/persons/merge/batch', {'merges': pairs})
    assert response.status_code == 202 and response.json['accepted'] == 2

    seen = []
    monkeypatch.setattr(app, '_merge_persons_batch_now', lambda uid, ps, progress=None: seen.append(ps) or {
        'results': [{'targetPersonId': 'a', 'success': True}, {'targetPersonId': 'b', 'success': False, 'error': 'base person not found'}]})
    msg = queue.sent[0]
    app._run_people_merge_job('u1', msg['jobId'], msg['payloadBlobName'])
    assert sorted(seen[0], key=lambda p: p['targetPersonId']) == pairs
    row = table.rows[('u1', msg['jobId'])]
    assert row['status'] == 'partial' and json.loads(row['result'])['merged'] == 1


def test_the_worker_routes_people_messages(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_run_people_delete_job', lambda *a: calls.append(('d',) + a))
    monkeypatch.setattr(app, '_run_faces_delete_job', lambda *a: calls.append(('f',) + a))
    monkeypatch.setattr(app, '_run_people_merge_job', lambda *a: calls.append(('m',) + a))
    for kind in ('people_delete', 'faces_delete', 'people_merge_batch'):
        app._handle_clustering_queue_payload({'type': kind, 'payloadBlobName': 'b'}, 'j', 'u1', kind)
    assert [c[0] for c in calls] == ['d', 'f', 'm']
