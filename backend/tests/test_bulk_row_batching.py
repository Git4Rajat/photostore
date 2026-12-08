"""Bulk actions read rows in groups and do not read a row again before writing it."""
from azure.core import MatchConditions

import app
import automatic_index_updates as automatic


class Entity(dict):
    def __init__(self, row, tag='v1'):
        super().__init__(row)
        self.metadata = {'etag': tag}


class Table:
    def __init__(self, names):
        self.rows = {name: Entity({'PartitionKey': 'u1', 'RowKey': name}) for name in names}
        self.queries, self.reads = [], []

    def query_entities(self, query):
        self.queries.append(query)
        return [row for name, row in self.rows.items() if f"RowKey eq '{name}'" in query]

    def get_entity(self, user=None, key=None, partition_key=None, row_key=None):
        row_key = row_key or key
        self.reads.append(row_key)
        return self.rows[row_key]


def setup(monkeypatch, table, *, big=False):
    monkeypatch.setattr(app, 'metadata_table_client', table)
    monkeypatch.setattr(app, 'table_fast_reader', None)
    monkeypatch.setattr(app, '_prefer_point_reads', lambda user: big)


def test_a_small_library_is_read_in_groups_that_keep_their_etags(monkeypatch):
    names = [f'p{i:03d}.jpg' for i in range(100)]
    table = Table(names)
    setup(monkeypatch, table)
    loaded = app._load_metadata_rows('u1', names + ['missing.jpg'])
    assert [name for name, _, _ in loaded] == names + ['missing.jpg']
    assert loaded[-1][1:] == (None, None)
    assert all(row.metadata['etag'] == 'v1' for _, row, _ in loaded[:-1])
    assert len(table.queries) == 7 and table.reads == []  # 101 names, 15 to a query


def test_a_big_library_is_read_by_key(monkeypatch):
    table = Table(['a', 'b', 'c'])
    setup(monkeypatch, table, big=True)
    assert [name for name, row, _ in app._load_metadata_rows('u1', ['a', 'b', 'c']) if row] == ['a', 'b', 'c']
    assert table.queries == [] and sorted(table.reads) == ['a', 'b', 'c']


def test_a_row_the_caller_holds_is_not_read_before_its_conditional_write():
    table = Table(['a', 'b'])
    operations = [('update', {'PartitionKey': 'u1', 'RowKey': name, 'rating': 1},
                   {'etag': 'v1', 'match_condition': MatchConditions.IfNotModified}) for name in 'ab']
    with automatic.held_metadata_rows([('u1', name, table.rows[name]) for name in 'ab']):
        assert automatic._prefetch_old_rows('metadata', table, operations) == {}
        for _, entity, options in operations:
            automatic.mutation_targets('metadata', table, 'update', entity, options)
    assert table.reads == []


def test_a_held_row_of_another_version_is_read_again():
    table = Table(['a'])
    entity = {'PartitionKey': 'u1', 'RowKey': 'a', 'rating': 1}
    with automatic.held_metadata_rows([('u1', 'a', Entity(entity, 'old'))]):
        automatic.mutation_targets('metadata', table, 'update', entity,
                                   {'etag': 'v1', 'match_condition': MatchConditions.IfNotModified})
    assert table.reads == ['a']


def test_a_face_row_the_caller_holds_is_not_read_before_its_update():
    table = Table(['f1', 'f2'])
    operations = [('update', {'PartitionKey': 'u1', 'RowKey': fid, 'sourceDeleted': True}, {}) for fid in ('f1', 'f2')]
    with automatic.held_rows('face', [('u1', fid, table.rows[fid]) for fid in ('f1', 'f2')]):
        assert automatic._prefetch_old_rows('face', table, operations) == {}
        # A row held as a face is not mistaken for a metadata row of the same key.
        assert automatic._cached_old('metadata', 'u1', 'f1', 'update', operations[0][1], {}) is None
    assert table.reads == []


def test_hiding_faces_reads_rows_in_groups(monkeypatch):
    names = [f'p{i:02d}.jpg' for i in range(30)]
    faces = Table([f'f{i:02d}' for i in range(30)])
    for i, row in enumerate(faces.rows.values()):
        row['filename'] = names[i]
    faces.submit_transaction = lambda operations: None
    lookups = []
    setup(monkeypatch, Table([]))
    monkeypatch.setattr(app, 'face_table_client', faces)
    monkeypatch.setattr(app, 'person_table_client', None)
    monkeypatch.setattr(app.storage_utils_module, 'get_face_ids_for_filenames',
                        lambda user, files, load: lookups.append(len(files)) or {n: [f'f{names.index(n):02d}'] for n in files})
    result = app._set_faces_source_deleted_for_filenames('u1', names, True)
    assert result['facesUpdated'] == 30
    assert lookups == [30] and len(faces.queries) == 2 and faces.reads == []
