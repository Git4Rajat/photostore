"""Large rate and date requests run as queued jobs, one at a time per library, oldest first."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import app
import index_events
from routes import photos as photo_routes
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

    def send_message(self, body, visibility_timeout=None):
        self.sent.append((json.loads(body), visibility_timeout))


@pytest.fixture
def queue(monkeypatch):
    q = Queue()
    monkeypatch.setattr(app, 'library_ops_queue_client', q)
    return q


@pytest.fixture
def writes(monkeypatch):
    calls = []

    def batch(uid, names, updates, per_name_updates=None):
        calls.append((list(names), dict(updates)))
        return {n: ('not_found' if n.startswith('gone') else 'saved') for n in names}

    monkeypatch.setattr(app, '_update_metadata_entities_batch', batch)
    monkeypatch.setattr(app, 'PHOTO_METADATA_JOB_CHUNK', 2)
    return calls


def _message(queue, index=0):
    return queue.sent[index][0]


def test_enqueue_rate_writes_a_job_a_payload_and_one_message(blobs, table, queue):
    out = app._enqueue_photo_rate_job('u1', ['a.jpg', 'b.jpg'], 4)
    assert out['status'] == 'queued' and out['deduped'] is False
    message = _message(queue)
    assert message['type'] == 'photo_rate' and message['rating'] == 4 and message['submittedAt']
    row = table.rows[('u1', out['jobId'])]
    assert row['status'] == 'queued' and row['totalItems'] == 2 and row['rating'] == 4


def test_the_same_rating_joins_and_a_different_rating_is_a_new_job(blobs, table, queue):
    first = app._enqueue_photo_rate_job('u1', ['a.jpg', 'b.jpg'], 4)
    again = app._enqueue_photo_rate_job('u1', ['b.jpg', 'a.jpg'], 4)
    other = app._enqueue_photo_rate_job('u1', ['a.jpg', 'b.jpg'], 5)
    assert again['deduped'] is True and again['jobId'] == first['jobId']
    assert other['deduped'] is False and other['jobId'] != first['jobId']
    assert len(queue.sent) == 2


def test_run_rate_writes_in_chunks_and_ends_done(blobs, table, queue, writes):
    names = ['a.jpg', 'b.jpg', 'c.jpg', 'd.jpg', 'e.jpg']
    job = app._enqueue_photo_rate_job('u1', names, 3)['jobId']
    app._run_photo_metadata_job('photo_rate', 'u1', job, _message(queue))
    assert [c[0] for c in writes] == [names[0:2], names[2:4], names[4:5]]
    assert all(c[1] == {'rating': 3} for c in writes)
    row = table.rows[('u1', job)]
    assert row['status'] == 'done' and row['processedItems'] == 5
    assert json.loads(row['result']) == {'rated': 5, 'errors': 0}


def test_a_missing_photo_makes_the_job_partial_and_keeps_its_name(blobs, table, queue, writes):
    job = app._enqueue_photo_rate_job('u1', ['a.jpg', 'gone.jpg'], 2)['jobId']
    app._run_photo_metadata_job('photo_rate', 'u1', job, _message(queue))
    row = table.rows[('u1', job)]
    assert row['status'] == 'partial' and row['failedItems'] == 1 and row['failedItemsBlob']


def test_run_date_writes_the_user_capture_field(blobs, table, queue, writes):
    job = app._enqueue_photo_date_job('u1', ['a.jpg', 'b.jpg'], '2020-05-01')['jobId']
    app._run_photo_metadata_job('photo_set_date', 'u1', job, _message(queue))
    assert writes == [(['a.jpg', 'b.jpg'], {app.ordering_utils.USER_CAPTURE_FIELD: '2020-05-01'})]
    assert table.rows[('u1', job)]['status'] == 'done'


def test_an_empty_date_removes_the_date(blobs, table, queue, writes):
    job = app._enqueue_photo_date_job('u1', ['a.jpg'], '')['jobId']
    app._run_photo_metadata_job('photo_set_date', 'u1', job, _message(queue))
    assert writes[0][1] == {app.ordering_utils.USER_CAPTURE_FIELD: ''}


def test_a_later_job_waits_for_the_earlier_one(blobs, table, queue, writes):
    first = app._enqueue_photo_rate_job('u1', ['a.jpg', 'b.jpg'], 3)['jobId']
    second = app._enqueue_photo_rate_job('u1', ['a.jpg', 'b.jpg'], 5)['jobId']
    later = _message(queue, 1)
    app._run_photo_metadata_job('photo_rate', 'u1', second, later)
    assert writes == []
    assert table.rows[('u1', second)]['status'] == 'queued'
    body, delay = queue.sent[-1]
    assert body['jobId'] == second and body['deferrals'] == 1 and delay == app.PHOTO_METADATA_DEFER_SECONDS
    # The first job runs, ends, and then the second one runs.
    app._run_photo_metadata_job('photo_rate', 'u1', first, _message(queue, 0))
    app._run_photo_metadata_job('photo_rate', 'u1', second, body)
    assert [c[1]['rating'] for c in writes] == [3, 5]


def test_a_dead_earlier_job_does_not_block(blobs, table, queue, writes):
    first = app._enqueue_photo_rate_job('u1', ['a.jpg'], 3)['jobId']
    second = app._enqueue_photo_rate_job('u1', ['a.jpg'], 5)['jobId']
    stale = (datetime.now(timezone.utc) - timedelta(minutes=app.CLUSTERING_ACTIVE_JOB_STALE_MINUTES + 5)).isoformat()
    table.rows[('u1', first)]['updatedAt'] = stale
    app._run_photo_metadata_job('photo_rate', 'u1', second, _message(queue, 1))
    assert [c[1]['rating'] for c in writes] == [5]


def test_another_library_does_not_block(blobs, table, queue, writes):
    app._enqueue_photo_rate_job('u2', ['a.jpg'], 3)
    mine = app._enqueue_photo_rate_job('u1', ['a.jpg'], 5)['jobId']
    app._run_photo_metadata_job('photo_rate', 'u1', mine, _message(queue, 1))
    assert [c[1]['rating'] for c in writes] == [5]


def test_a_job_that_waits_too_long_fails(blobs, table, queue, writes):
    app._enqueue_photo_rate_job('u1', ['a.jpg'], 3)
    second = app._enqueue_photo_rate_job('u1', ['a.jpg'], 5)['jobId']
    message = {**_message(queue, 1), 'deferrals': app.PHOTO_METADATA_MAX_DEFERRALS}
    app._run_photo_metadata_job('photo_rate', 'u1', second, message)
    assert table.rows[('u1', second)]['status'] == 'failed'
    assert writes == [] and len(queue.sent) == 2


def test_active_wording_names_the_action(table):
    row = {'jobType': 'photo_rate', 'totalItems': 3000, 'processedItems': 1200}
    assert app._job_active_text('photo_rate', 'running', row) == 'Rating 3000 photos… 40%'
    row['jobType'] = 'photo_set_date'
    assert app._job_active_text('photo_set_date', 'running', row).startswith('Setting the date on 3000 photos')


@pytest.fixture
def routes(monkeypatch):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, 'PHOTO_METADATA_ASYNC_THRESHOLD', 3)
    seen = {'queued': [], 'inline': []}
    monkeypatch.setattr(app, '_enqueue_photo_rate_job',
                        lambda uid, names, rating: seen['queued'].append(('rate', list(names), rating)) or {'status': 'queued', 'jobId': 'j1'})
    monkeypatch.setattr(app, '_enqueue_photo_date_job',
                        lambda uid, names, date: seen['queued'].append(('date', list(names), date)) or {'status': 'queued', 'jobId': 'j2'})
    monkeypatch.setattr(app, '_update_metadata_entities_batch',
                        lambda uid, names, updates, per=None: seen['inline'].append(list(names)) or {n: 'saved' for n in names})
    return seen


def _post(view, body):
    with app.app.test_request_context('/x', method='POST', json=body):
        result = getattr(photo_routes, view)()
        response, status = result if isinstance(result, tuple) else (result, 200)
        return status, response.get_json()


def test_rate_at_the_limit_is_queued(routes):
    status, body = _post('rate_multiple_photos', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg'], 'rating': 4})
    assert status == 202 and body['jobId'] == 'j1' and body['accepted'] == 3 and body['rated'] == []
    assert routes['queued'] == [('rate', ['a.jpg', 'b.jpg', 'c.jpg'], 4)] and routes['inline'] == []


def test_rate_below_the_limit_stays_in_the_request(routes):
    status, body = _post('rate_multiple_photos', {'filenames': ['a.jpg', 'b.jpg'], 'rating': 4})
    assert status == 200 and body['rated'] == ['a.jpg', 'b.jpg'] and routes['queued'] == []


def test_a_bad_rating_never_queues(routes):
    status, _ = _post('rate_multiple_photos', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg'], 'rating': 9})
    assert status == 400 and routes['queued'] == []


def test_date_at_the_limit_is_queued_with_its_text(routes):
    status, body = _post('set_capture_date_multiple', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg'], 'date': '2020-05-01'})
    assert status == 202 and body['jobId'] == 'j2' and body['date'] == '2020-05-01'
    assert routes['queued'][0][2] == '2020-05-01'


def test_a_bad_date_never_queues(routes):
    status, _ = _post('set_capture_date_multiple', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg'], 'date': 'soon'})
    assert status == 400 and routes['queued'] == []


def test_queue_failure_is_503(routes, monkeypatch):
    monkeypatch.setattr(app, '_enqueue_photo_rate_job', lambda *a: {'status': 'failed', 'jobId': 'j3'})
    status, body = _post('rate_multiple_photos', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg'], 'rating': 1})
    assert status == 503 and body['success'] is False
