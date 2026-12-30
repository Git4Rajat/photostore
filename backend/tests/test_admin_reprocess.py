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


def test_wave_owned_library_admits_each_photo_to_a_wave_and_reruns_every_step(reprocess, monkeypatch):
    invoke, calls = reprocess
    monkeypatch.setattr(app, '_library_cut_over_to_waves', lambda uid: True)
    monkeypatch.setattr(app, 'ipwork_queue_client', None)
    admitted = []
    monkeypatch.setattr(app, '_reprocess_photo_through_wave',
                        lambda uid, name: admitted.append(name) or {'status': 'queued'})
    payload, status = invoke({'filenames': ['a.jpg', 'clip.mov'], 'steps': ['ocr']})
    assert status == 200 and payload['queued'] == 1 and payload['skipped'] == 1 and payload['failed'] == 0
    assert payload['waveOwned'] is True and payload['steps'] == ['preview', 'thumbnail', 'exif', 'ocr', 'ai_vision', 'map_detection', 'face']
    assert admitted == ['a.jpg'] and calls == []


def test_wave_owned_library_counts_failures_and_skips(reprocess, monkeypatch):
    invoke, _ = reprocess
    monkeypatch.setattr(app, '_library_cut_over_to_waves', lambda uid: True)
    outcomes = {'a.jpg': {'status': 'skipped', 'reason': 'upload_only_benchmark'}, 'b.jpg': RuntimeError('boom')}

    def admit(uid, name):
        if isinstance(outcomes[name], Exception):
            raise outcomes[name]
        return outcomes[name]
    monkeypatch.setattr(app, '_reprocess_photo_through_wave', admit)
    payload, status = invoke({'filenames': ['a.jpg', 'b.jpg']})
    assert status == 200 and (payload['queued'], payload['skipped'], payload['failed']) == (0, 1, 1)


@pytest.fixture
def wave_photo(monkeypatch):
    """A wave-owned photo whose storage and wave calls are recorded."""
    import processing_generation, storage_utils, wave_policy, wave_settlement
    row = {'RowKey': 'a.jpg', 'anonymousImageId': 'photo-1', 'processingRevision': 'rev-2'}
    events = []
    monkeypatch.setattr(processing_generation, 'enforcement_enabled', lambda: True)
    monkeypatch.setattr(app, 'jobs_table_client', object())
    monkeypatch.setattr(app, '_get_metadata_entity', lambda uid, name: dict(row))
    monkeypatch.setattr(wave_policy, 'require_capability', lambda store, role, **k: events.append('capability'))
    monkeypatch.setattr(storage_utils, 'supersede_processing_generation',
                        lambda uid, name, record_supersession=False: events.append(('supersede', record_supersession)) or dict(row, **state['entity']))
    monkeypatch.setattr(wave_settlement, 'reconcile_supersession', lambda store, metadata, entity: events.append('reconcile') or 'wave-1')
    monkeypatch.setattr(wave_settlement, 'admit_reprocess', lambda store, entity: events.append('admit') or 'wave-1')
    from routes import upload_wave_shadow
    monkeypatch.setattr(upload_wave_shadow, '_drive', lambda store, wave_id, **k: events.append(('drive', wave_id)))
    monkeypatch.setattr(app, 'storage_utils_module', storage_utils)
    state = {'entity': {}, 'row': row}
    return events, state


def test_wave_reprocess_supersedes_then_reconciles_the_old_revision(wave_photo):
    events, state = wave_photo
    state['entity'] = {'waveSupersessionBacklog': '["rev-1"]'}
    assert app._reprocess_photo_through_wave('owner', 'a.jpg') == {'status': 'queued'}
    assert events == ['capability', ('supersede', True), 'reconcile', ('drive', 'wave-1')]


def test_wave_reprocess_admits_a_row_that_never_had_a_revision(wave_photo):
    events, state = wave_photo
    assert app._reprocess_photo_through_wave('owner', 'a.jpg') == {'status': 'queued'}
    assert events == ['capability', ('supersede', True), 'admit', ('drive', 'wave-1')]


def test_wave_reprocess_stays_queued_when_releasing_the_wave_fails(wave_photo, monkeypatch):
    from routes import upload_wave_shadow
    events, _ = wave_photo
    monkeypatch.setattr(upload_wave_shadow, '_drive', lambda store, wave_id, **k: (_ for _ in ()).throw(RuntimeError('queue down')))
    assert app._reprocess_photo_through_wave('owner', 'a.jpg') == {'status': 'queued'}
    assert events == ['capability', ('supersede', True), 'admit']


def test_wave_reprocess_refuses_a_photo_that_was_never_admitted_through_a_wave(wave_photo, monkeypatch):
    events, state = wave_photo
    monkeypatch.setattr(app, '_get_metadata_entity', lambda uid, name: {'RowKey': name})
    with pytest.raises(RuntimeError):
        app._reprocess_photo_through_wave('owner', 'a.jpg')
    assert events == []


def test_wave_reprocess_needs_generation_enforcement(wave_photo, monkeypatch):
    import processing_generation
    events, _ = wave_photo
    monkeypatch.setattr(processing_generation, 'enforcement_enabled', lambda: False)
    with pytest.raises(RuntimeError):
        app._reprocess_photo_through_wave('owner', 'a.jpg')
    assert events == []
