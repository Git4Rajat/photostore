"""The worker side of a deferred merge/undo rewrite: it honours the hint, recomputes the embedding, and the
acknowledgement clears everything it did (and nothing newer)."""
import json
from types import SimpleNamespace

import app
from tests.fakes import FakeTable

USER = 'u1'


def _people(monkeypatch, **row):
    persons = FakeTable()
    persons.upsert_entity({'PartitionKey': USER, 'RowKey': 'A', 'name': 'Asha', 'faceIds': json.dumps(['f1', 'f2', 'f3']), **row})
    monkeypatch.setattr(app, 'person_table_client', persons)
    return persons


def _capture(monkeypatch):
    seen = {'loaded': [], 'rebuilt': [], 'rep': []}
    monkeypatch.setattr(app, '_load_face_rows_by_ids',
                        lambda user, ids: seen['loaded'].append(list(ids)) or {i: {'filename': f'{i}.jpg'} for i in ids})
    monkeypatch.setattr(app, '_rebuild_metadata_faces_for_filenames', lambda user, names, **k: seen['rebuilt'].append(sorted(names)))
    monkeypatch.setattr(app, '_update_person_rep_embedding', lambda user, pid, **k: seen['rep'].append(pid))
    return seen


def test_a_hint_limits_the_rewrite_to_the_moved_faces(monkeypatch):
    _people(monkeypatch, labelMembershipPending=True, labelRewriteFaceIds=json.dumps(['f2']), labelRepPending=True)
    seen = _capture(monkeypatch)
    app._update_label_memberships(USER, ['A'])
    assert seen['loaded'] == [['f2']] and seen['rebuilt'] == [['f2.jpg']] and seen['rep'] == ['A']


def test_without_a_hint_the_whole_person_is_rewritten(monkeypatch):
    _people(monkeypatch, labelMembershipPending=True, labelRewriteFaceIds='')
    seen = _capture(monkeypatch)
    app._update_label_memberships(USER, ['A'])
    assert seen['loaded'] == [['f1', 'f2', 'f3']] and seen['rep'] == []


def test_an_embedding_only_intent_does_not_rewrite_photos(monkeypatch):
    _people(monkeypatch, labelRepPending=True)
    seen = _capture(monkeypatch)
    app._update_label_memberships(USER, ['A'])
    assert seen['rep'] == ['A'] and seen['rebuilt'] == []


def test_the_ack_clears_the_hint_and_the_flags_only_for_the_same_token(monkeypatch):
    persons = _people(monkeypatch, labelPending='t1', labelMembershipPending=True,
                      labelRewriteFaceIds='["f2"]', labelRepPending=True)
    monkeypatch.setattr(app, 'people_dirty_set_table_client', None)
    import index_work
    monkeypatch.setattr(index_work, 'acknowledge_dirty', lambda *a, **k: None)
    import index_publication
    monkeypatch.setattr(index_publication, 'check', lambda: None)

    app._ack_person_labels(USER, SimpleNamespace(rows={'A': {'pendingToken': 'newer'}}))
    assert persons.rows[(USER, 'A')]['labelPending'] == 't1'                  # a newer intent is left alone

    app._ack_person_labels(USER, SimpleNamespace(rows={'A': {'pendingToken': 't1'}}))
    row = persons.rows[(USER, 'A')]
    assert row['labelPending'] == '' and row['labelMembershipPending'] is False
    assert row['labelRewriteFaceIds'] == '' and row['labelRepPending'] is False
