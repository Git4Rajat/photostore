import threading
import time

import pytest

import app as app_module
import write_behind


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(write_behind, 'ENABLED', True)
    monkeypatch.setattr(write_behind, 'queue', write_behind.WriteBehindQueue(workers=2))
    monkeypatch.setattr(app_module.password_auth, 'validate_session_token',
                        lambda secret, token: {'sub': 'u1', 'lib': 'lib1', 'exp': 9e9, 'iat': 1})
    monkeypatch.setattr(app_module, '_people_features_available', lambda: True)
    app_module.app.config['TESTING'] = True
    return app_module.app.test_client()


H = {'Authorization': 'Bearer x'}


def test_queue_orders_per_key_and_waits_idle():
    q = write_behind.WriteBehindQueue(workers=3)
    seen = []
    for i in range(5):
        q.submit('a', lambda i=i: (time.sleep(0.01), seen.append(i)))
    assert q.wait_idle('a', 5)
    assert seen == [0, 1, 2, 3, 4]
    assert not q.has_pending('a')


def test_queue_cap_refuses(monkeypatch):
    monkeypatch.setattr(write_behind, 'PER_LIBRARY_CAP', 1)
    q = write_behind.WriteBehindQueue(workers=1)
    gate, started = threading.Event(), threading.Event()
    assert q.submit('a', lambda: (started.set(), gate.wait(5)))
    assert started.wait(5)              # the first job is running, so the waiting line is empty
    assert q.submit('a', lambda: None)  # one waiting is the cap
    assert not q.submit('a', lambda: None)
    gate.set()
    assert q.drain(5)


def test_merge_acknowledged_before_apply_and_replayed(client, monkeypatch):
    applied = []
    gate = threading.Event()

    def core(user_id, person_id, merge_ids, **kw):
        gate.wait(5)
        applied.append((user_id, person_id, merge_ids, app_module.request.environ.get('photostore.merge_id')))
        return {'mergeId': app_module.request.environ.get('photostore.merge_id')}

    monkeypatch.setattr(app_module, '_merge_persons_core', core)
    monkeypatch.setattr(app_module, '_require_user_id', lambda require_auth=False: ('lib1', None))
    monkeypatch.setattr(app_module, '_person_is_named', lambda *a: False)
    monkeypatch.setattr(app_module, 'mark_people_dirty', lambda *a, **k: None)
    monkeypatch.setattr(app_module, 'touch_user_people_index_state', lambda *a, **k: None)
    monkeypatch.setattr(app_module, '_trigger_indexer_rebuild', lambda *a, **k: None)

    started = time.perf_counter()
    resp = client.post('/api/persons/p1/merge', json={'mergeIds': ['p2']}, headers=H)
    assert time.perf_counter() - started < 0.5
    body = resp.get_json()
    assert resp.status_code == 200 and body['success'] and body['queued'] and body['mergeId']
    assert applied == []
    gate.set()
    assert write_behind.queue.wait_idle('lib1', 5)
    assert applied == [('lib1', 'p1', ['p2'], body['mergeId'])]


def test_invalid_token_falls_through(client, monkeypatch):
    def bad(secret, token):
        raise ValueError('bad')
    monkeypatch.setattr(app_module.password_auth, 'validate_session_token', bad)
    resp = client.post('/api/persons/p1/merge', json={'mergeIds': ['p2']}, headers=H)
    assert resp.status_code == 401


def test_invalid_body_is_answered_synchronously(client):
    resp = client.post('/api/photos/rate-multiple', json={'filenames': ['a.jpg'], 'rating': 9}, headers=H)
    assert resp.status_code == 400
    resp = client.post('/api/persons/p1/merge', json={'mergeIds': 'nope'}, headers=H)
    assert resp.status_code in (400, 401, 503)


def test_replay_failure_is_recorded(client, monkeypatch):
    monkeypatch.setattr(app_module, '_require_user_id',
                        lambda require_auth=False: (None, (app_module.jsonify({'error': 'no'}), 403)))
    resp = client.post('/api/photos/delete', json={'filenames': ['a.jpg']}, headers=H)
    assert resp.status_code == 200
    assert write_behind.queue.wait_idle('lib1', 5)
    assert write_behind.queue.failures('lib1')[0]['op'] == 'delete'


def test_other_requests_wait_for_pending(client, monkeypatch):
    gate = threading.Event()
    write_behind.queue.submit('lib1', lambda: gate.wait(5))
    threading.Timer(0.2, gate.set).start()
    monkeypatch.setattr(write_behind, 'BARRIER_SECONDS', 5)
    started = time.perf_counter()
    client.get('/api/albums/index', headers=H)
    assert time.perf_counter() - started >= 0.15


def test_like_acknowledged_only_with_explicit_target(client, monkeypatch):
    monkeypatch.setattr(app_module, '_require_user_id', lambda require_auth=False: ('lib1', None))
    resp = client.post('/api/photos/a.jpg/like', json={'liked': True}, headers=H)
    assert resp.get_json()['queued'] and resp.get_json()['liked'] is True
    assert write_behind.queue.wait_idle('lib1', 5)
    bare = client.post('/api/photos/a.jpg/like', json={}, headers=H)
    assert 'queued' not in (bare.get_json() or {})


def test_label_acknowledged(client, monkeypatch):
    monkeypatch.setattr(app_module, '_require_user_id', lambda require_auth=False: ('lib1', None))
    resp = client.post('/api/persons/p1/label', json={'name': 'Mum'}, headers=H)
    body = resp.get_json()
    assert body['queued'] and body['name'] == 'Mum'
    assert write_behind.queue.wait_idle('lib1', 5)
    assert client.post('/api/persons/p1/label', json={'name': 5}, headers=H).status_code == 400
