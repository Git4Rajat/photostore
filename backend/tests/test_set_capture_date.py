"""Tests for POST /photos/set-capture-date -- giving undated photos (scans, downloads) a date by hand,
with the same {filenames: [...]} body as /photos/rate-multiple plus one shared ``date``."""
from __future__ import annotations

import app
from routes.photos import set_capture_date_multiple


def _patch_common(monkeypatch, known_filenames):
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('owner', None))
    monkeypatch.setattr(app, '_validate_media_filename', lambda name: name if name in known_filenames else None)
    monkeypatch.setattr(
        app, '_get_metadata_entity',
        lambda uid, name: {'RowKey': name} if name in known_filenames else None,
    )


def _post(body):
    with app.app.test_request_context('/photos/set-capture-date', method='POST', json=body):
        response = set_capture_date_multiple()
    return response if isinstance(response, tuple) else (response, response.status_code)


def test_sets_the_date_on_every_valid_photo(monkeypatch):
    _patch_common(monkeypatch, {'a.jpg', 'b.jpg'})
    updated = []
    monkeypatch.setattr(app, '_update_metadata_entity_fields', lambda uid, name, fields: updated.append((name, fields)) or fields)

    response, status = _post({'filenames': ['a.jpg', 'b.jpg'], 'date': '1998-07-14'})

    body = response.get_json()
    assert status == 200 and body['success'] is True
    assert sorted(body['updated']) == ['a.jpg', 'b.jpg'] and body['date'] == '1998-07-14'
    assert sorted(updated) == [('a.jpg', {'userCaptureDate': '1998-07-14'}), ('b.jpg', {'userCaptureDate': '1998-07-14'})]


def test_null_date_removes_the_date_a_person_set(monkeypatch):
    _patch_common(monkeypatch, {'a.jpg'})
    updated = []
    monkeypatch.setattr(app, '_update_metadata_entity_fields', lambda uid, name, fields: updated.append(fields) or fields)

    response, _ = _post({'filenames': ['a.jpg'], 'date': None})

    assert response.get_json()['date'] is None
    assert updated == [{'userCaptureDate': ''}]


def test_rejects_a_bad_or_future_date_without_writing(monkeypatch):
    _patch_common(monkeypatch, {'a.jpg'})
    monkeypatch.setattr(app, '_update_metadata_entity_fields', lambda *a, **k: (_ for _ in ()).throw(AssertionError('wrote')))

    for bad in ('yesterday', '1850-01-01', '2999-01-01'):
        _, status = _post({'filenames': ['a.jpg'], 'date': bad})
        assert status == 400


def test_reports_errors_for_missing_photos(monkeypatch):
    _patch_common(monkeypatch, {'a.jpg'})
    monkeypatch.setattr(app, '_update_metadata_entity_fields', lambda uid, name, fields: fields)

    response, _ = _post({'filenames': ['a.jpg', 'missing.jpg'], 'date': '2001-02-03'})

    body = response.get_json()
    assert body['updated'] == ['a.jpg'] and any('missing.jpg' in e for e in body['errors'])
