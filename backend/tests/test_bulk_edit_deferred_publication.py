"""Bulk set-date and rate publish their index change once per request, not once per photo."""
from __future__ import annotations

import contextlib

import app
from routes.photos import rate_multiple_photos, set_capture_date_multiple

NAMES = ['a.jpg', 'b.jpg', 'c.jpg']


def _patch(monkeypatch, events):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('owner', None))
    monkeypatch.setattr(app, '_validate_media_filename', lambda name: name if name in NAMES else None)
    monkeypatch.setattr(app, '_get_metadata_entity', lambda uid, name: {'RowKey': name})
    def batch(uid, names, fields):
        events.extend(('write', n) for n in names)
        return {n: 'saved' for n in names}

    monkeypatch.setattr(app, '_update_metadata_entities_batch', batch)

    @contextlib.contextmanager
    def deferred(user_id):
        events.append(('enter', user_id))
        try:
            yield
        finally:
            events.append(('exit', user_id))

    monkeypatch.setattr(app.storage_utils_module, 'deferred_index_publication', deferred)


def _post(route, path, body):
    with app.app.test_request_context(path, method='POST', json=body):
        response = route()
    return response if not isinstance(response, tuple) else response[0]


def _assert_one_deferral_around_every_write(events):
    assert [e for e in events if e[0] != 'write'] == [('enter', 'owner'), ('exit', 'owner')]
    assert events[0] == ('enter', 'owner') and events[-1] == ('exit', 'owner')
    assert sorted(name for kind, name in events if kind == 'write') == NAMES


def test_set_capture_date_defers_publication_for_the_whole_request(monkeypatch):
    events = []
    _patch(monkeypatch, events)
    body = _post(set_capture_date_multiple, '/photos/set-capture-date', {'filenames': NAMES, 'date': '2020-01-02'}).get_json()
    assert body['success'] is True and sorted(body['updated']) == NAMES
    _assert_one_deferral_around_every_write(events)


def test_rate_multiple_defers_publication_for_the_whole_request(monkeypatch):
    events = []
    _patch(monkeypatch, events)
    body = _post(rate_multiple_photos, '/photos/rate-multiple', {'filenames': NAMES, 'rating': 4}).get_json()
    assert body['success'] is True and sorted(body['rated']) == NAMES
    _assert_one_deferral_around_every_write(events)
