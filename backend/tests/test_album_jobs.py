"""Queued album jobs: a large add to one album, and a smart album for one rule."""
import json

import pytest

import app
import index_events
from routes import albums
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
    monkeypatch.setattr(app, '_albums_table_available', lambda: True)
    return table, queue, store


def test_a_large_add_is_queued_with_its_album(env, monkeypatch):
    table, queue, _ = env
    monkeypatch.setattr(app, 'ALBUM_ADD_ASYNC_THRESHOLD', 2)
    monkeypatch.setattr(app, '_load_album_entity', lambda uid, aid: {'RowKey': aid})
    monkeypatch.setattr(albums, 'add_photos_now', lambda *a, **k: pytest.fail('must queue'))
    with app.app.test_request_context('/api/albums/al/photos/add', method='POST', json={'filenames': ['a.jpg', 'b.jpg']}):
        response, status = albums.add_photos_to_album('al')
    assert status == 202 and response.get_json()['accepted'] == 2
    assert queue.sent[0]['type'] == 'album_add_photos' and queue.sent[0]['albumId'] == 'al'
    assert table.rows[('u1', queue.sent[0]['jobId'])]['albumId'] == 'al'


def test_the_same_add_to_the_same_album_joins_the_active_job(env):
    _, queue, _ = env
    first = app._enqueue_album_add_job('u1', 'al', ['a.jpg', 'b.jpg'])
    again = app._enqueue_album_add_job('u1', 'al', ['b.jpg', 'a.jpg'])
    other = app._enqueue_album_add_job('u1', 'other', ['a.jpg', 'b.jpg'])
    assert again['deduped'] is True and again['jobId'] == first['jobId']
    assert other['jobId'] != first['jobId'] and len(queue.sent) == 2


def _run_add(env, add_result):
    table, queue, _ = env
    out = app._enqueue_album_add_job('u1', 'al', ['a.jpg', 'b.jpg', 'c.jpg'])
    msg = queue.sent[0]
    app._run_album_add_job('u1', msg['jobId'], msg['payloadBlobName'], 'al')
    return table.rows[('u1', out['jobId'])]


def test_add_job_ends_done(env, monkeypatch):
    monkeypatch.setattr(albums, 'add_photos_now', lambda uid, aid, names: ({'added': list(names), 'errors': []}, 200))
    row = _run_add(env, None)
    assert row['status'] == 'done' and app._humanize_job(row)['message'] == '3 photos added.'


def test_add_job_with_missing_photos_ends_partial(env, monkeypatch):
    monkeypatch.setattr(albums, 'add_photos_now', lambda uid, aid, names: ({'added': ['a.jpg'], 'errors': ['b.jpg: Not found', 'c.jpg: Not found']}, 200))
    row = _run_add(env, None)
    view = app._humanize_job(row)
    assert row['status'] == 'partial' and view['title'] == 'Photos added to album with errors'


def test_add_job_to_a_missing_album_ends_failed_without_a_retry(env, monkeypatch):
    monkeypatch.setattr(albums, 'add_photos_now', lambda uid, aid, names: ({'error': 'Album not found'}, 404))
    row = _run_add(env, None)
    assert row['status'] == 'failed'


def test_smart_album_is_always_queued_once_per_rule(env):
    _, queue, _ = env
    with app.app.test_request_context('/api/albums/autocreate', method='POST', json={'rule': 'upload'}):
        response, status = albums.autocreate_albums()
    assert status == 202 and queue.sent[0] == {
        'type': 'smart_album_create', 'userId': 'u1', 'user_id': 'u1', 'jobId': response.get_json()['jobId'], 'rule': 'recent-upload'}
    with app.app.test_request_context('/api/albums/autocreate', method='POST', json={'rule': 'recent_upload'}):
        again, status = albums.autocreate_albums()
    assert status == 202 and again.get_json()['jobId'] == response.get_json()['jobId'] and len(queue.sent) == 1


def test_a_bad_rule_is_still_a_400(env):
    with app.app.test_request_context('/api/albums/autocreate', method='POST', json={'rule': 'nope'}):
        response, status = albums.autocreate_albums()
    assert status == 400


def test_smart_album_job_reports_the_new_album(env, monkeypatch):
    table, queue, _ = env
    monkeypatch.setattr(albums, 'create_smart_album_now',
                        lambda uid, rule: ({'count': 1, 'photoCount': 12, 'album': {'id': 'al9'}}, 200))
    out = app._enqueue_smart_album_job('u1', 'location')
    app._run_smart_album_job('u1', out['jobId'], 'location')
    row = table.rows[('u1', out['jobId'])]
    view = app._humanize_job(row)
    assert row['status'] == 'done' and json.loads(row['result'])['albumId'] == 'al9'
    assert view['title'] == 'Smart album created'


def test_smart_album_job_failure_ends_failed(env, monkeypatch):
    table, _, _ = env
    monkeypatch.setattr(albums, 'create_smart_album_now', lambda uid, rule: ({'error': 'Unable to read photo metadata.'}, 503))
    out = app._enqueue_smart_album_job('u1', 'location')
    app._run_smart_album_job('u1', out['jobId'], 'location')
    assert table.rows[('u1', out['jobId'])]['status'] == 'failed'


def test_the_worker_routes_album_messages(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_run_album_add_job', lambda *a: calls.append(('add',) + a))
    monkeypatch.setattr(app, '_run_smart_album_job', lambda *a: calls.append(('smart',) + a))
    app._handle_clustering_queue_payload({'type': 'album_add_photos', 'payloadBlobName': 'b', 'albumId': 'al'}, 'j', 'u1', 'album_add_photos')
    app._handle_clustering_queue_payload({'type': 'smart_album_create', 'rule': 'location'}, 'j2', 'u1', 'smart_album_create')
    assert calls == [('add', 'u1', 'j', 'b', 'al'), ('smart', 'u1', 'j2', 'location')]


def test_an_unknown_job_type_goes_back_to_the_queue(monkeypatch):
    # A newer web revision can queue a type an older worker does not know. The worker must not
    # acknowledge it, or the job is lost.
    with pytest.raises(app.UnsupportedJobType):
        app._handle_clustering_queue_payload({'type': 'brand_new_job'}, 'j', 'u1', 'brand_new_job')


def test_a_message_without_a_job_id_is_still_dropped_quietly():
    app._handle_clustering_queue_payload({'type': 'brand_new_job'}, '', 'u1', 'brand_new_job')
