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


def _mergeable(ran, rating, names):
    data = {'rating': rating}
    return write_behind.MergeableJob(lambda body, merged: ran.append((body, merged)), data,
                                     'rate|' + str(rating), names)


def test_waiting_edits_of_one_kind_merge_into_one_apply(monkeypatch):
    monkeypatch.setattr(write_behind, 'COALESCE_MAX_NAMES', 400)
    q = write_behind.WriteBehindQueue(workers=1)
    gate, started, ran = threading.Event(), threading.Event(), []
    assert q.submit('a', lambda: (started.set(), gate.wait(5)))
    assert started.wait(5)                       # the line is now empty behind a running job
    for i in range(3):
        assert q.submit('a', _mergeable(ran, 4, [f'p{i}', 'shared']))
    assert q.pending_count('a') == 2             # the running job and ONE merged job
    gate.set()
    assert q.wait_idle('a', 5)
    assert len(ran) == 1
    body, merged = ran[0]
    assert merged == 3
    import json
    assert json.loads(body) == {'rating': 4, 'filenames': ['p0', 'shared', 'p1', 'p2']}


def test_merge_keeps_arrival_order_and_respects_kind_and_cap(monkeypatch):
    monkeypatch.setattr(write_behind, 'COALESCE_MAX_NAMES', 4)
    q = write_behind.WriteBehindQueue(workers=1)
    gate, started, ran = threading.Event(), threading.Event(), []
    assert q.submit('a', lambda: (started.set(), gate.wait(5)))
    assert started.wait(5)
    assert q.submit('a', _mergeable(ran, 4, ['a1', 'a2']))
    assert q.submit('a', _mergeable(ran, 0, ['b1']))          # another rating: its own job, after the first
    assert q.submit('a', _mergeable(ran, 4, ['c1', 'c2']))    # last job is rating 0, so no merge across it
    assert q.submit('a', _mergeable(ran, 4, ['c3', 'c4', 'c5']))  # would pass the cap of 4: separate job
    assert q.pending_count('a') == 1 + 4
    gate.set()
    assert q.wait_idle('a', 5)
    import json
    assert [json.loads(b)['filenames'] for b, _ in ran] == [['a1', 'a2'], ['b1'], ['c1', 'c2'], ['c3', 'c4', 'c5']]


def test_a_started_job_is_never_merged_into(monkeypatch):
    monkeypatch.setattr(write_behind, 'COALESCE_MAX_NAMES', 400)
    q = write_behind.WriteBehindQueue(workers=1)
    gate, started, ran = threading.Event(), threading.Event(), []
    first = write_behind.MergeableJob(lambda body, merged: (started.set(), gate.wait(5), ran.append((body, merged))),
                                      {'rating': 4}, 'rate|4', ['x'])
    assert q.submit('a', first)
    assert started.wait(5)
    assert q.submit('a', _mergeable(ran, 4, ['y']))           # first is running, so this waits separately
    assert q.pending_count('a') == 2
    gate.set()
    assert q.wait_idle('a', 5)
    assert [m for _, m in ran] == [1, 1]


def test_quick_deletes_through_the_route_replay_as_one_merged_request(client, monkeypatch):
    """Requests that arrive while a delete is applying wait as one job and replay with every name."""
    seen = []
    gate = threading.Event()

    def soft_delete(user_id, names):
        seen.append(list(names))
        gate.wait(5)
        return {'deleted': list(names), 'errors': []}

    monkeypatch.setattr(app_module, '_require_user_id', lambda require_auth=False: ('lib1', None))
    monkeypatch.setattr(app_module, '_soft_delete_photos_now', soft_delete)
    first = client.post('/api/photos/delete', json={'filenames': ['a.jpg']}, headers=H)
    assert first.status_code == 200
    deadline = time.time() + 5
    while not seen and time.time() < deadline:          # the first delete is now applying (held at the gate)
        time.sleep(0.01)
    for name in ('b.jpg', 'c.jpg', 'd.jpg'):
        resp = client.post('/api/photos/delete', json={'filenames': [name]}, headers=H)
        assert resp.status_code == 200 and resp.get_json()['queued'] is True
        assert resp.get_json()['deleted'] == [name]       # each caller is told about its own photos
    gate.set()
    assert write_behind.queue.wait_idle('lib1', 5)
    assert seen == [['a.jpg'], ['b.jpg', 'c.jpg', 'd.jpg']]
