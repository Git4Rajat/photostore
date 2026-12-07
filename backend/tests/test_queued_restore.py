"""Large restores run as a queued job so the request answers before the ingress timeout."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import app
from routes import photos as photo_routes


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('owner', None))
    monkeypatch.setattr(app, 'BULK_MUTATION_ASYNC_THRESHOLD', 2000)
    monkeypatch.setattr(app, 'RESTORE_ASYNC_THRESHOLD', 3)
    calls = {'rows': [], 'queued': []}
    monkeypatch.setattr(app, '_restore_deleted_rows',
                        lambda uid, names: calls['rows'].append(list(names)) or {n: 'restored' for n in names})
    monkeypatch.setattr(app, '_enqueue_photo_restore_job',
                        lambda uid, names: calls['queued'].append(list(names)) or {'status': 'queued', 'jobId': 'j1'})
    monkeypatch.setattr(photo_routes, '_finish_restore', lambda *a, **k: {})
    return calls


def _post(path, body=None):
    with app.app.test_request_context(path, method='POST', json=body or {}):
        result = getattr(photo_routes, 'restore_all_trashed_photos' if path.endswith('-all') else 'restore_trashed_photos')()
        response, status = result if isinstance(result, tuple) else (result, 200)
        return status, response.get_json()


def test_restore_all_over_threshold_is_queued_whole(ctx, monkeypatch):
    names = [f'{i}.jpg' for i in range(5)]
    monkeypatch.setattr(app, '_trash_index_entries', lambda uid: [{'RowKey': n} for n in names])
    status, body = _post('/api/photos/trash/restore-all')
    assert status == 202 and body['jobId'] == 'j1' and body['accepted'] == 5 and body['restored'] == []
    assert ctx['queued'] == [names] and ctx['rows'] == []


def test_restore_all_under_threshold_stays_inline(ctx, monkeypatch):
    monkeypatch.setattr(app, '_trash_index_entries', lambda uid: [{'RowKey': 'a.jpg'}, {'RowKey': 'b.jpg'}])
    status, body = _post('/api/photos/trash/restore-all')
    assert status == 200 and body['restored'] == ['a.jpg', 'b.jpg']
    assert ctx['queued'] == []


def test_selected_restore_over_threshold_is_queued(ctx):
    status, body = _post('/api/photos/trash/restore', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg']})
    assert status == 202 and body['accepted'] == 3
    assert ctx['rows'] == []


def test_queue_failure_is_503(ctx, monkeypatch):
    monkeypatch.setattr(app, '_enqueue_photo_restore_job', lambda *a: {'status': 'failed', 'jobId': 'j2'})
    status, body = _post('/api/photos/trash/restore', {'filenames': ['a.jpg', 'b.jpg', 'c.jpg']})
    assert status == 503 and body['success'] is False


def test_job_restores_in_chunks_and_finishes_once(monkeypatch):
    names = [f'{i}.jpg' for i in range(5)]
    monkeypatch.setattr(app, 'RESTORE_CHUNK_SIZE', 2)
    monkeypatch.setattr(app, 'download_file_from_blob', lambda *a: json.dumps({'filenames': names}).encode())
    monkeypatch.setattr(app, '_delete_blob_if_present', lambda *a: None)
    chunks, finished, statuses = [], [], []
    monkeypatch.setattr(app, '_restore_deleted_rows',
                        lambda uid, chunk: chunks.append(list(chunk)) or {n: ('restored' if n != '3.jpg' else 'not_found') for n in chunk})
    monkeypatch.setattr(photo_routes, '_finish_restore', lambda uid, restored, reason: finished.append((list(restored), reason)) or {})
    monkeypatch.setattr(app, '_upsert_job_status',
                        lambda job, uid, kind, state, **kw: statuses.append((kind, state, kw.get('processedItems'), kw.get('result'))))
    app._run_photo_restore_job('owner', 'j1', 'blob')
    assert chunks == [names[0:2], names[2:4], names[4:5]]
    assert finished == [(['0.jpg', '1.jpg', '2.jpg', '4.jpg'], 'photo-restore-job')]
    assert statuses[-1] == ('photo_restore', 'partial', 5, {'restored': 4, 'errors': 1})


def test_job_failure_is_recorded_and_reraised(monkeypatch):
    monkeypatch.setattr(app, 'download_file_from_blob', lambda *a: json.dumps({'filenames': ['a.jpg']}).encode())
    monkeypatch.setattr(app, '_restore_deleted_rows', lambda *a: (_ for _ in ()).throw(OSError('storage outage')))
    statuses = []
    monkeypatch.setattr(app, '_upsert_job_status', lambda job, uid, kind, state, **kw: statuses.append(state))
    with pytest.raises(OSError):
        app._run_photo_restore_job('owner', 'j1', 'blob')
    assert statuses[-1] == 'failed'
