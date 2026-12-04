"""Writers prove a face write is unowned-only so the wrapper can skip the library revision (finding A1)."""
import pytest

import app
import clustering_lease
import library_revision_scope as scope
from face_write_batch import face_write_batch, flush
from processing_fence import result_fence, write_artifact
from test_processing_fence import world  # noqa: F401  (fixture)


class Recorder:
    """Records whether the exemption scope was active at the moment each write reached the table."""
    def __init__(self, table):
        self.table, self.seen = table, []

    def __getattr__(self, name):
        attr = getattr(self.table, name)
        if name not in ('update_entity', 'create_entity', 'upsert_entity', 'submit_transaction'):
            return attr
        def call(*args, **kwargs):
            self.seen.append((name, scope.active()))
            return attr(*args, **kwargs)
        return call


def face(key, **fields):
    return dict(PartitionKey='lib', RowKey=key, filename='photo.jpg', **fields)


@pytest.mark.parametrize('enabled', [False, True])
def test_batched_unowned_faces_run_exempt_only_when_enabled(world, monkeypatch, enabled):
    monkeypatch.setenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'true' if enabled else 'false')
    table = Recorder(world[1])
    with result_fence(world[4]), face_write_batch(True, lambda: None):
        for key in ('a', 'b'):
            write_artifact(table, face(key), previous_known=True)
        flush()
    assert table.seen == [('submit_transaction', enabled)]


def test_a_page_with_any_assigned_face_publishes(world, monkeypatch):
    monkeypatch.setenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'true')
    faces = world[1]
    assigned = face('owned', personId='p1')
    faces.create_entity(dict(assigned))
    table = Recorder(faces)
    with result_fence(world[4]), face_write_batch(True, lambda: None):
        write_artifact(table, face('new'), previous_known=True)
        # Re-writing an assigned face (previous row owned) must publish even though nothing else does.
        write_artifact(table, dict(assigned, confidence=.5), previous=faces.get_entity('lib', 'owned'),
                       previous_known=True)
        flush()
    assert table.seen == [('submit_transaction', False)]


@pytest.mark.parametrize('previous_fields, expected', [({}, True), ({'personId': 'p1'}, False),
                                                       ({'rejected': True}, False)])
def test_direct_update_is_exempt_only_when_the_replaced_row_is_unowned(world, monkeypatch, previous_fields, expected):
    monkeypatch.setenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'true')
    faces = world[1]
    faces.create_entity(face('f', **previous_fields))
    table = Recorder(faces)
    with result_fence(world[4]):
        write_artifact(table, face('f', confidence=.5), previous=faces.get_entity('lib', 'f'), previous_known=True)
    assert table.seen == [('update_entity', expected)]


class _Table:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def test_wrapper_skips_publication_inside_the_writer_scope_for_face_writes_only(monkeypatch):
    publishes = []
    monkeypatch.setattr(clustering_lease, 'mark_library_changed', lambda *args: publishes.append(args[2]))
    monkeypatch.setattr(app, 'PEOPLE_ASSIGNMENT_ENGINE', 'faiss')
    monkeypatch.setattr(app, 'blob_service_client', object())
    faces = app._InvalidatingTableClient(_Table(), lambda partition: None)
    people = app._InvalidatingTableClient(_Table(), lambda partition: None)
    monkeypatch.setattr(app, 'face_table_client', faces)
    row = {'PartitionKey': 'lib', 'RowKey': 'f1'}
    with scope.unowned_write():
        faces.update_entity(dict(row), etag='x')
        faces.submit_transaction([('update', dict(row), {})])
        assert publishes == []
        people.update_entity(dict(row), etag='x')  # Person rows are never exempt.
    assert publishes == ['lib', 'lib']
    faces.update_entity(dict(row), etag='x')  # The scope does not leak past its block.
    assert publishes == ['lib'] * 4


@pytest.fixture
def wrapped(monkeypatch):
    publishes = []
    monkeypatch.setattr(clustering_lease, 'mark_library_changed', lambda *args: publishes.append(args[2]))
    monkeypatch.setattr(app, 'PEOPLE_ASSIGNMENT_ENGINE', 'faiss')
    monkeypatch.setattr(app, 'blob_service_client', object())
    client = app._InvalidatingTableClient(_Table(), lambda partition: None)
    monkeypatch.setattr(app, 'face_table_client', client)
    return client, publishes


ROW = {'PartitionKey': 'lib', 'RowKey': 'f1', 'filename': 'a.jpg'}


@pytest.mark.parametrize('enabled, call, expected', [
    # Flag off: today's rule, unchanged (including REPLACE upserts).
    (False, lambda c: c.upsert_entity(dict(ROW)), 0),
    (False, lambda c: c.upsert_entity(dict(ROW), mode='Replace'), 0),
    (False, lambda c: c.create_entity(dict(ROW)), 0),
    # Flag on: a create cannot overwrite anything; an upsert needs the writer's proof.
    (True, lambda c: c.create_entity(dict(ROW)), 0),
    (True, lambda c: c.upsert_entity(dict(ROW)), 2),
    (True, lambda c: c.upsert_entity(dict(ROW), mode='Replace'), 2),
    (True, lambda c: c.create_entity(dict(ROW, personId='p1')), 2),
])
def test_upsert_exemption_needs_the_writers_proof_when_the_flag_is_on(wrapped, monkeypatch, enabled, call, expected):
    monkeypatch.setenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'true' if enabled else 'false')
    client, publishes = wrapped
    call(client)
    assert publishes == ['lib'] * expected


def test_proven_upsert_is_exempt_even_with_the_flag_on(wrapped, monkeypatch):
    monkeypatch.setenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'true')
    client, publishes = wrapped
    with scope.unowned_write():
        client.upsert_entity(dict(ROW))
    assert publishes == []


@pytest.mark.parametrize('previous, previous_known, expected', [
    (None, True, True),                       # new face: nothing owned is replaced
    ({'personId': 'p1'}, True, False),        # existing assigned face
    ({'rejected': True}, True, False),        # existing curated face
    (None, False, False),                     # previous row never read: no proof
])
def test_unfenced_write_artifact_upsert_proves_ownership_from_the_row_it_read(world, monkeypatch, previous,
                                                                              previous_known, expected):
    monkeypatch.setenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'true')
    table = Recorder(world[1])
    previous_row = None if previous is None else face('f', **previous)
    write_artifact(table, face('f'), previous=previous_row, previous_known=previous_known)
    assert table.seen == [('upsert_entity', expected)]
