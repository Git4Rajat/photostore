"""Restore and the shared bulk photo job: queueing, de-duplication, partial ends and the failed list."""
import json

import pytest

import app
import index_events
from routes import photos
from tests.fakes import FakeTable


@pytest.fixture
def blobs(monkeypatch):
    store = {}
    monkeypatch.setattr(app, 'upload_file_to_blob', lambda container, name, data, ctype=None: store.__setitem__((container, name), data))
    monkeypatch.setattr(app, 'download_file_from_blob', lambda container, name: store[(container, name)])
    monkeypatch.setattr(app, '_delete_blob_if_present', lambda container, name: store.pop((container, name), None))
    return store


@pytest.fixture
def table(monkeypatch):
    fake = FakeTable()
    monkeypatch.setattr(app, 'jobs_table_client', fake)
    monkeypatch.setattr(index_events, 'publish_job', lambda *a: None)
    return fake


class Queue:
    def __init__(self):
        self.sent = []

    def send_message(self, body):
        self.sent.append(json.loads(body))


@pytest.fixture
def queue(monkeypatch):
    q = Queue()
    monkeypatch.setattr(app, 'library_ops_queue_client', q)
    return q


def test_enqueue_writes_one_job_one_message_and_the_payload(blobs, table, queue):
    out = app._enqueue_photo_restore_job('u1', ['a.jpg', 'b.jpg'])
    assert out['status'] == 'queued' and out['deduped'] is False
    assert len(queue.sent) == 1 and queue.sent[0]['type'] == 'photo_restore'
    row = table.rows[('u1', out['jobId'])]
    assert row['status'] == 'queued' and row['totalItems'] == 2
    assert len(blobs) == 1


def test_the_same_request_joins_the_active_job(blobs, table, queue):
    first = app._enqueue_photo_restore_job('u1', ['a.jpg', 'b.jpg'])
    second = app._enqueue_photo_restore_job('u1', ['b.jpg', 'a.jpg'])
    assert second['deduped'] is True and second['jobId'] == first['jobId']
    assert len(queue.sent) == 1 and len(blobs) == 1
    assert ('u1', first['jobId']) in table.rows
    assert [k for k in table.rows if k[1].startswith('photo-restore:')] == [('u1', first['jobId'])]


def test_a_different_list_gets_its_own_job(blobs, table, queue):
    first = app._enqueue_photo_restore_job('u1', ['a.jpg'])
    second = app._enqueue_photo_restore_job('u1', ['b.jpg'])
    assert second['jobId'] != first['jobId'] and len(queue.sent) == 2


def test_no_queue_fails_the_job_and_removes_the_payload(monkeypatch, blobs, table):
    monkeypatch.setattr(app, 'library_ops_queue_client', None)
    out = app._enqueue_photo_restore_job('u1', ['a.jpg'])
    assert out['status'] == 'failed'
    assert table.rows[('u1', out['jobId'])]['errorCode'] == 'queue_unavailable'
    assert blobs == {}


def _run(monkeypatch, blobs, table, queue, restorer):
    monkeypatch.setattr(app, '_restore_photos_now', restorer)
    out = app._enqueue_photo_restore_job('u1', ['a.jpg', 'b.jpg', 'c.jpg'])
    msg = queue.sent[0]
    app._run_photo_restore_job('u1', msg['jobId'], msg['payloadBlobName'])
    return table.rows[('u1', out['jobId'])], out['jobId']


def test_all_restored_ends_done(monkeypatch, blobs, table, queue):
    row, _ = _run(monkeypatch, blobs, table, queue,
                  lambda u, names, **k: {'restored': list(names), 'errors': [], 'success': True})
    assert row['status'] == 'done' and row['failedItems'] == 0
    assert 'failedItemsBlob' not in row and blobs == {}


def test_some_failed_ends_partial_and_keeps_the_failed_names(monkeypatch, blobs, table, queue):
    row, job_id = _run(monkeypatch, blobs, table, queue,
                       lambda u, names, **k: {'restored': ['a.jpg'], 'errors': ['b.jpg: Not found', 'c.jpg: Not found'], 'success': True})
    assert row['status'] == 'partial' and row['failedItems'] == 2
    assert json.loads(blobs[(app.BLOB_MERGE_PAYLOADS_CONTAINER, row['failedItemsBlob'])]) == {'filenames': ['b.jpg', 'c.jpg']}
    view = app._humanize_job(row)
    assert view['hasFailedList'] is True and view['title'] == 'Photos restored with errors'


def test_none_restored_ends_failed(monkeypatch, blobs, table, queue):
    row, _ = _run(monkeypatch, blobs, table, queue,
                  lambda u, names, **k: {'restored': [], 'errors': [f'{n}: Not found' for n in names], 'success': False})
    assert row['status'] == 'failed' and row['errorCode'] == 'internal'


def test_a_crash_fails_the_job_and_keeps_the_payload_for_the_retry(monkeypatch, blobs, table, queue):
    def boom(*a, **k):
        raise RuntimeError('storage down')
    monkeypatch.setattr(app, '_restore_photos_now', boom)
    out = app._enqueue_photo_restore_job('u1', ['a.jpg'])
    msg = queue.sent[0]
    with pytest.raises(RuntimeError):
        app._run_photo_restore_job('u1', msg['jobId'], msg['payloadBlobName'])
    assert table.rows[('u1', out['jobId'])]['status'] == 'failed' and len(blobs) == 1


def test_soft_delete_with_errors_now_ends_partial(monkeypatch, blobs, table, queue):
    monkeypatch.setattr(app, '_soft_delete_photos_now',
                        lambda u, names, progress=None: {'deleted': ['a.jpg'], 'errors': ['b.jpg: boom'], 'success': True})
    out = app._enqueue_photo_soft_delete_job('u1', ['a.jpg', 'b.jpg'])
    msg = queue.sent[0]
    app._run_photo_soft_delete_job('u1', msg['jobId'], msg['payloadBlobName'])
    assert table.rows[('u1', out['jobId'])]['status'] == 'partial'


def test_the_worker_routes_restore_messages(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_run_photo_restore_job', lambda *a: calls.append(a))
    app._handle_clustering_queue_payload(
        {'type': 'photo_restore', 'userId': 'u1', 'jobId': 'j', 'payloadBlobName': 'b'}, 'j', 'u1', 'photo_restore')
    assert calls == [('u1', 'j', 'b')]


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_validate_media_filename', lambda n: n if isinstance(n, str) and n.endswith('.jpg') else None)
    return app.app.test_client()


def test_restore_route_queues_at_its_own_threshold(monkeypatch, http):
    monkeypatch.setattr(app, 'RESTORE_ASYNC_THRESHOLD', 2)
    monkeypatch.setattr(app, '_restore_photos_now', lambda *a, **k: pytest.fail('must queue'))
    monkeypatch.setattr(app, '_enqueue_photo_restore_job', lambda u, names: {'status': 'queued', 'jobId': 'j1'})
    response = http.post('/api/photos/trash/restore', json={'filenames': ['a.jpg', 'b.jpg']})
    assert response.status_code == 202 and response.json['jobId'] == 'j1' and response.json['accepted'] == 2


def test_restore_all_queues_the_whole_trash(monkeypatch, http):
    seen = []
    monkeypatch.setattr(app, 'RESTORE_ASYNC_THRESHOLD', 2)
    monkeypatch.setattr(app, '_trash_index_entries', lambda u: [{'RowKey': 'a.jpg'}, {'RowKey': 'b.jpg'}])
    monkeypatch.setattr(app, '_enqueue_photo_restore_job', lambda u, names: seen.append(names) or {'status': 'queued', 'jobId': 'j2'})
    assert http.post('/api/photos/trash/restore-all').status_code == 202
    assert seen == [['a.jpg', 'b.jpg']]


def test_restore_queue_failure_is_503(monkeypatch, http):
    monkeypatch.setattr(app, 'RESTORE_ASYNC_THRESHOLD', 1)
    monkeypatch.setattr(app, '_enqueue_photo_restore_job', lambda *a: {'status': 'failed', 'jobId': 'j'})
    assert http.post('/api/photos/trash/restore', json={'filenames': ['a.jpg']}).status_code == 503


def test_failed_items_route_returns_the_kept_names(monkeypatch, http, blobs):
    blobs[(app.BLOB_MERGE_PAYLOADS_CONTAINER, 'bulk-mutations/u1/j.failed.json')] = b'{"filenames":["b.jpg"]}'
    monkeypatch.setattr(app, '_get_job_row', lambda pk, jid: {'failedItemsBlob': 'bulk-mutations/u1/j.failed.json'})
    response = http.get('/api/jobs/j/failed-items')
    assert response.json == {'jobId': 'j', 'filenames': ['b.jpg']}
    assert response.headers['Cache-Control'] == 'no-store'


def test_failed_items_route_never_reads_another_librarys_blob(monkeypatch, http, blobs):
    monkeypatch.setattr(app, '_get_job_row', lambda pk, jid: {'failedItemsBlob': 'bulk-mutations/other/j.failed.json'})
    assert http.get('/api/jobs/j/failed-items').json['filenames'] == []
