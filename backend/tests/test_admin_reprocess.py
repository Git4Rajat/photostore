import pytest

import app
from routes import admin


@pytest.fixture
def reprocess(monkeypatch):
    monkeypatch.setattr(app, '_require_library_owner_id', lambda *a, **k: ('owner', None))
    monkeypatch.setattr(app, '_library_cut_over_to_waves', lambda uid: False)
    monkeypatch.setattr(app, 'ipwork_queue_client', object())
    monkeypatch.setattr(app, '_invalidate_metadata_scan_cache', lambda uid: None)
    calls = []
    monkeypatch.setattr(app, '_enqueue_processing_steps',
                        lambda uid, name, steps, force=False: calls.append(('reset', name, tuple(steps), force)) or {s: {'status': 'queued'} for s in steps})
    monkeypatch.setattr(app, '_queue_ipwork_processing',
                        lambda uid, name, steps=None, **kw: calls.append(('queue', name, tuple(steps))) or {'status': 'queued'})

    def invoke(body):
        with app.app.test_request_context('/api/admin/reprocess/photos', method='POST', json=body):
            response = admin.admin_reprocess_photos()
        response, status = response if isinstance(response, tuple) else (response, response.status_code)
        return response.get_json(), status
    return invoke, calls


def test_queues_named_photos_and_skips_videos(reprocess):
    invoke, calls = reprocess
    payload, status = invoke({'filenames': ['a.jpg', 'clip.mov'], 'steps': ['ocr', 'face']})
    assert status == 200 and payload['queued'] == 1 and payload['skipped'] == 1
    assert ('reset', 'a.jpg', ('ocr', 'face'), True) in calls and ('queue', 'a.jpg', ('ocr', 'face')) in calls


@pytest.mark.parametrize('body,code', [
    ({'filenames': []}, 'invalid_filenames'),
    ({'filenames': ['a.jpg'] * 51 + [str(i) for i in range(51)]}, 'invalid_filenames'),
    ({'filenames': ['a.jpg'], 'steps': ['bogus']}, 'invalid_steps'),
])
def test_rejects_bad_input(reprocess, body, code):
    invoke, _ = reprocess
    payload, status = invoke(body)
    assert status == 400 and payload['code'] == code


def test_wave_owned_library_is_refused(reprocess, monkeypatch):
    invoke, calls = reprocess
    monkeypatch.setattr(app, '_library_cut_over_to_waves', lambda uid: True)
    payload, status = invoke({'filenames': ['a.jpg']})
    assert status == 409 and payload['code'] == 'wave_owned_library' and calls == []
