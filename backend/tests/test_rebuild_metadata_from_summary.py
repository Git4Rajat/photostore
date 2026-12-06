"""A caller that already holds the face rows (merge, undo) rewrites photo metadata with no per-photo face reads."""
import json

import app
from tests.fakes import FakeTable

USER = 'u1'


def test_faces_come_from_the_supplied_summary_not_from_point_reads(monkeypatch):
    metadata, faces, persons = FakeTable(), FakeTable(), FakeTable()
    for n in range(4):
        metadata.upsert_entity({'PartitionKey': USER, 'RowKey': f'p{n}.jpg', 'faces': '[]', 'faceCount': 0, 'peopleIds': '[]'})
    persons.upsert_entity({'PartitionKey': USER, 'RowKey': 'A', 'name': 'Asha', 'faceIds': '["f0","f1"]'})
    summary = {
        'f0': {'PartitionKey': USER, 'RowKey': 'f0', 'filename': 'p0.jpg', 'personId': 'A'},
        'f1': {'PartitionKey': USER, 'RowKey': 'f1', 'filename': 'p1.jpg', 'personId': 'A'},
        'f2': {'PartitionKey': USER, 'RowKey': 'f2', 'filename': 'other.jpg', 'personId': 'A'},
    }
    monkeypatch.setattr(app, 'metadata_table_client', metadata)
    monkeypatch.setattr(app, 'face_table_client', faces)          # empty: any point read would find nothing
    monkeypatch.setattr(app, 'person_table_client', persons)
    monkeypatch.setattr(app, '_load_searchable_person_name_index', lambda uid: {'A': 'Asha'})
    monkeypatch.setattr(app, '_person_group_roots', lambda uid: {})
    monkeypatch.setattr(app, '_photo_processing_complete', lambda entity: False)
    monkeypatch.setattr(app, '_invalidate_metadata_scan_cache', lambda uid: None)
    monkeypatch.setattr(app, 'metadata_updates_affect_search_indexes', lambda updates: False)
    monkeypatch.setattr(app, 'metadata_updates_affect_sort_index', lambda updates: False)

    result = app._rebuild_metadata_faces_for_filenames(USER, ['p0.jpg', 'p1.jpg', 'p2.jpg'], face_summary=summary)

    assert result['updatedFiles'] == 2
    assert json.loads(metadata.rows[(USER, 'p0.jpg')]['peopleIds']) == ['A']
    assert metadata.rows[(USER, 'p0.jpg')]['faceCount'] == 1
    assert metadata.rows[(USER, 'p2.jpg')]['faceCount'] == 0       # no faces in the summary: left as it was
