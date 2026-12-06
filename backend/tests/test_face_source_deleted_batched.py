"""Hiding a deleted photo's faces writes whole groups per transaction, not one tracked write per row."""
import app
from tests.fakes import FakeTable

USER = 'u1'


def _library(monkeypatch, photos=30, people=5):
    faces, members, persons = FakeTable(), FakeTable(), FakeTable()
    index = {}
    for n in range(photos):
        name, face, person = f'p{n}.jpg', f'face-{n}', f'person-{n % people}'
        faces.upsert_entity({'PartitionKey': USER, 'RowKey': face, 'filename': name, 'personId': person})
        members.upsert_entity({'PartitionKey': person, 'RowKey': face, 'userId': USER, 'filename': name})
        persons.upsert_entity({'PartitionKey': USER, 'RowKey': person, 'name': person})
        index[name] = [face]
    monkeypatch.setattr(app, 'face_table_client', faces)
    monkeypatch.setattr(app, 'person_members_table_client', members)
    monkeypatch.setattr(app, 'person_table_client', persons)
    monkeypatch.setattr(app, 'get_face_ids_for_filename', lambda user, name: index.get(name, []))
    monkeypatch.setattr(app, 'touch_user_people_index_state', lambda *a, **k: None)
    monkeypatch.setattr(app, 'mark_people_dirty', lambda *a, **k: None)
    return faces, members, persons


def test_whole_selection_is_a_handful_of_transactions(monkeypatch):
    faces, members, persons = _library(monkeypatch)

    result = app._set_faces_source_deleted_for_filenames(USER, [f'p{n}.jpg' for n in range(30)], True)

    assert result == {'facesUpdated': 30, 'membersUpdated': 30, 'personsTouched': 5}
    assert len(faces.submit_transaction_calls) == 1
    assert len(members.submit_transaction_calls) == 5          # one per person partition
    assert len(persons.submit_transaction_calls) == 1
    assert all(row['sourceDeleted'] is True and row['sourceDeletedAt'] for row in faces.rows.values())
    assert all(row['sourceDeleted'] == '1' for row in members.rows.values())
    assert all(row['sourceVisibilityUpdatedAt'] for row in persons.rows.values())


def test_restore_clears_the_markers(monkeypatch):
    faces, members, _ = _library(monkeypatch, photos=4, people=2)
    names = [f'p{n}.jpg' for n in range(4)]
    app._set_faces_source_deleted_for_filenames(USER, names, True)

    app._set_faces_source_deleted_for_filenames(USER, names, False)

    assert all(row['sourceDeleted'] is False and row['sourceDeletedAt'] == '' for row in faces.rows.values())
    assert all(row['sourceDeleted'] == '' for row in members.rows.values())


def test_a_failed_face_transaction_falls_back_to_row_by_row(monkeypatch):
    faces, members, _ = _library(monkeypatch, photos=6, people=2)
    monkeypatch.setattr(faces, 'submit_transaction', lambda operations: (_ for _ in ()).throw(RuntimeError('race')))

    result = app._set_faces_source_deleted_for_filenames(USER, [f'p{n}.jpg' for n in range(6)], True)

    assert result['facesUpdated'] == 6 and result['membersUpdated'] == 6
    assert all(row['sourceDeleted'] is True for row in faces.rows.values())


def test_a_face_removed_after_lookup_is_skipped_not_recreated(monkeypatch):
    faces, members, _ = _library(monkeypatch, photos=3, people=1)
    faces.delete_entity(USER, 'face-1')

    result = app._set_faces_source_deleted_for_filenames(USER, ['p0.jpg', 'p1.jpg', 'p2.jpg'], True)

    assert result['facesUpdated'] == 2
    assert (USER, 'face-1') not in faces.rows
