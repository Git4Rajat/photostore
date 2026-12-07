"""Undo answers once the face, member and person rows are back; the embeddings and photo metadata are the worker's."""
import json

import app
from tests.test_merge_persons_core import _world


def _env(monkeypatch):
    persons, faces = _world(monkeypatch)
    blobs = {}
    monkeypatch.setattr(app, 'upload_file_to_blob', lambda container, name, data, *a, **k: blobs.__setitem__(name, data))
    monkeypatch.setattr(app, 'download_file_from_blob', lambda container, name: blobs[name])
    monkeypatch.setattr(app, '_delete_blob_if_present', lambda container, name: blobs.pop(name, None))
    monkeypatch.setattr(app, '_resync_person_rule_albums_for_many', lambda *a, **k: None)
    monkeypatch.setattr(app, '_resync_person_rule_albums', lambda *a, **k: None)
    monkeypatch.setattr(app, 'mark_people_dirty', lambda *a, **k: None)
    monkeypatch.setattr(app, 'touch_user_people_index_state', lambda *a, **k: None)
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('u1', None))
    monkeypatch.setattr(app, '_people_features_available', lambda: True)
    return persons, faces


def test_undo_leaves_embeddings_and_photo_metadata_to_the_worker(monkeypatch):
    persons, faces = _env(monkeypatch)
    published = []
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda uid, pid, row: published.append(pid) or True)
    merge_id = app._merge_persons_core('u1', 'A', ['B'])['mergeId']
    for name in ('_update_person_rep_embedding', '_rebuild_metadata_faces_for_filenames'):
        monkeypatch.setattr(app, name, lambda *a, **k: (_ for _ in ()).throw(AssertionError('done in the request')))
    published.clear()

    response = app.app.test_client().post(f'/api/persons/merge/{merge_id}/undo')

    assert response.status_code == 200
    assert {faces.get_entity('u1', f)['personId'] for f in ('f2', 'f3')} == {'B'}
    assert json.loads(persons.get_entity('u1', 'B')['faceIds']) == ['f2', 'f3']
    for pid in ('A', 'B'):
        row = persons.get_entity('u1', pid)
        assert row['labelMembershipPending'] is True and row['labelRepPending'] is True
        assert row['labelRewriteFaceIds'] == ''          # a restored name can change every photo: full rewrite
    assert sorted(published) == ['A', 'B']


def test_undo_does_the_work_itself_when_the_intent_cannot_be_recorded(monkeypatch):
    persons, faces = _env(monkeypatch)
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda *a: True)
    merge_id = app._merge_persons_core('u1', 'A', ['B'])['mergeId']
    monkeypatch.setattr(app, 'publish_person_label_intent', lambda *a: False)       # no worker to hand it to
    done = []
    monkeypatch.setattr(app, '_update_person_rep_embedding', lambda uid, pid, **k: done.append(('rep', pid)) or [])
    monkeypatch.setattr(app, '_rebuild_metadata_faces_for_filenames', lambda uid, names, **k: done.append(('meta', sorted(names))) or {})

    assert app.app.test_client().post(f'/api/persons/merge/{merge_id}/undo').status_code == 200

    assert {kind for kind, _ in done} == {'rep', 'meta'}
