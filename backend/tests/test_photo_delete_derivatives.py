"""Deleting a photo removes its previews and derived thumbnails, not just image/thumbnail/metadata.

Before this, the per-photo delete left ``preview/<name>.jpg`` and the immutable ``derived/v1`` blobs behind,
so every deleted photo leaked roughly a megabyte (measured 2026-12-07 on the live library).
"""
from __future__ import annotations

import hashlib
import json

import pytest

import app
import processing_artifacts as pa

LIB = 'lib-A'
PHOTO = 'anon-uuid-1'
OTHER = 'anon-uuid-2'


@pytest.fixture
def deleted(monkeypatch):
    calls = []
    monkeypatch.setattr(app, 'BLOB_IMAGE_CONTAINER', 'images')
    monkeypatch.setattr(app, 'BLOB_THUMBNAIL_CONTAINER', 'thumbs')
    monkeypatch.setattr(app, '_delete_blob_if_present', lambda container, name: calls.append((container, name)) or None)
    monkeypatch.setattr(app, '_batch_delete_blobs', lambda container, names: calls.extend((container, n) for n in names) or [])
    return calls


def _receipt(library, photo, kind, revision='rev1'):
    sha = hashlib.sha256(kind.encode()).hexdigest()
    return json.dumps(dict(schemaVersion=1, library=library, photoId=photo, revision=revision, kind=kind,
                           blob=pa.published_name(library, photo, revision, kind, sha), sha256=sha))


def _thumb_names(calls):
    return {name for container, name in calls if container == 'thumbs'}


def test_published_receipts_are_deleted(deleted):
    row = {'PartitionKey': LIB, 'anonymousImageId': PHOTO,
           'thumbnailArtifact': _receipt(LIB, PHOTO, 'thumbnail'), 'previewArtifact': _receipt(LIB, PHOTO, 'preview')}
    assert app._delete_photo_blobs_if_present(PHOTO, ['IMG.jpg'], library_id=LIB, metadata=row) == []
    names = _thumb_names(deleted)
    assert {json.loads(row['thumbnailArtifact'])['blob'], json.loads(row['previewArtifact'])['blob']} <= names
    assert {f'preview/{PHOTO}.jpg', f'grid/{PHOTO}.webp', f'metadata/{PHOTO}.bin', PHOTO} <= names


def test_direct_derivative_names_are_recomputed_from_the_marker(deleted):
    marker = pa.direct_id(LIB, PHOTO)
    row = {'PartitionKey': LIB, 'anonymousImageId': PHOTO, 'derivativeId': marker}  # finalized, no receipt yet
    app._delete_photo_blobs_if_present(PHOTO, library_id=LIB, metadata=row)
    assert {pa.direct_name(LIB, PHOTO, k, marker) for k in ('thumbnail', 'preview')} <= _thumb_names(deleted)


def test_receipt_aimed_outside_the_library_or_photo_is_ignored():
    foreign = _receipt('lib-B', PHOTO, 'preview')
    other_photo = _receipt(LIB, OTHER, 'thumbnail')
    forged = json.loads(_receipt(LIB, PHOTO, 'preview')) | {'blob': 'derived/v1/not-my-scope/x/preview/y.jpg'}
    row = {'PartitionKey': LIB, 'anonymousImageId': PHOTO, 'previewArtifact': foreign, 'thumbnailArtifact': other_photo}
    assert pa.owned_derivative_names(row, LIB) == set()
    assert pa.owned_derivative_names({**row, 'previewArtifact': json.dumps(forged)}, LIB) == set()
    assert pa.owned_derivative_names({'previewArtifact': '{not json', 'thumbnailArtifact': '[]'}, LIB) == set()
    assert pa.owned_derivative_names({'derivativeId': 'f' * 32, 'anonymousImageId': PHOTO}, LIB) == set()


def test_abandoned_reservation_recomputes_direct_names(deleted):
    app._delete_photo_blobs_if_present(PHOTO, library_id=LIB, reservation=True)
    marker = pa.direct_id(LIB, PHOTO)
    assert {f'preview/{PHOTO}.jpg', pa.direct_name(LIB, PHOTO, 'preview', marker)} <= _thumb_names(deleted)


def test_failed_derivative_delete_is_reported(monkeypatch):
    monkeypatch.setattr(app, 'BLOB_IMAGE_CONTAINER', 'images')
    monkeypatch.setattr(app, 'BLOB_THUMBNAIL_CONTAINER', 'thumbs')
    monkeypatch.setattr(app, '_delete_blob_if_present',
                        lambda container, name: 'delete failed' if name.startswith('preview/') else None)
    assert app._delete_photo_blobs_if_present(PHOTO, library_id=LIB, metadata={}) == ['blob derivative: delete failed']


def _hard_delete_setup(monkeypatch, rows, shared=()):
    import processing_cleanup
    monkeypatch.setattr(processing_cleanup, 'fence_photo_deletion', lambda *a: None)
    monkeypatch.setattr(app, '_get_metadata_entity', lambda user, name: rows.get(name))
    monkeypatch.setattr(app, '_shared_names_in_batch', lambda names, user: set(shared))
    monkeypatch.setattr(app, 'delete_image_name_mapping', lambda *a, **k: None)
    monkeypatch.setattr(app, '_batch_remove_faces_for_filenames', lambda user, names: set())
    monkeypatch.setattr(app, '_batch_delete_table_entities', lambda *a, **k: set())
    monkeypatch.setattr(app, 'delete_hash_index_entries', lambda *a, **k: None)
    monkeypatch.setattr(app, 'delete_filename_owner_entry', lambda *a, **k: None)
    monkeypatch.setattr(app, '_batch_remove_job_rows', lambda *a, **k: None)
    monkeypatch.setattr(app, '_batch_remove_filenames_from_albums', lambda *a, **k: None)
    monkeypatch.setattr(app, '_run_artifact_cleanup_in_background', lambda user: None)
    monkeypatch.setattr(app, 'embeddings_table_client', None)


def test_hard_delete_chunk_removes_derivatives_and_skips_shared_photos(deleted, monkeypatch):
    rows = {
        'a.jpg': {'PartitionKey': LIB, 'RowKey': 'a.jpg', 'anonymousImageId': PHOTO,
                  'previewArtifact': _receipt(LIB, PHOTO, 'preview')},
        'b.jpg': {'PartitionKey': LIB, 'RowKey': 'b.jpg', 'anonymousImageId': OTHER,
                  'previewArtifact': _receipt(LIB, OTHER, 'preview')},
    }
    _hard_delete_setup(monkeypatch, rows, shared={'b.jpg'})
    done, errors, _ = app._hard_delete_photos_chunk(LIB, ['a.jpg', 'b.jpg'])
    assert (done, errors) == (['a.jpg', 'b.jpg'], [])
    names = _thumb_names(deleted)
    assert json.loads(rows['a.jpg']['previewArtifact'])['blob'] in names and f'preview/{PHOTO}.jpg' in names
    assert json.loads(rows['b.jpg']['previewArtifact'])['blob'] not in names and f'preview/{OTHER}.jpg' not in names


def test_hard_delete_chunk_keeps_the_row_when_a_derivative_delete_fails(deleted, monkeypatch):
    rows = {'a.jpg': {'PartitionKey': LIB, 'RowKey': 'a.jpg', 'anonymousImageId': PHOTO}}
    _hard_delete_setup(monkeypatch, rows)
    monkeypatch.setattr(app, '_batch_delete_blobs',
                        lambda container, names: [n for n in names if n.startswith('preview/')])
    done, errors, _ = app._hard_delete_photos_chunk(LIB, ['a.jpg'])
    assert done == [] and len(errors) == 1 and errors[0].startswith('a.jpg: blob derivative: delete failed')
