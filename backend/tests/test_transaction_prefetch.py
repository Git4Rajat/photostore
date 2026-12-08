"""A tracked transaction reads its previous rows together, not one at a time."""
import threading

from azure.core.exceptions import ResourceNotFoundError

import automatic_index_updates as automatic


class Table:
    """Answers a read only once `expected` reads are waiting, so a sequential caller times out."""

    def __init__(self, rows, expected=0):
        self.rows, self.reads = rows, []
        self.barrier = threading.Barrier(expected, timeout=5) if expected else None

    def get_entity(self, user, key):
        self.reads.append(key)
        if self.barrier:
            self.barrier.wait()
        row = self.rows.get(key)
        if isinstance(row, Exception):
            raise row
        if row is None:
            raise ResourceNotFoundError('missing')
        return row


def operations(*names):
    return [('update', {'PartitionKey': 'u1', 'RowKey': name}, {}) for name in names]


def test_rows_of_one_transaction_are_read_side_by_side():
    table = Table({name: {'RowKey': name} for name in 'abcd'}, expected=4)
    rows = automatic._prefetch_old_rows('metadata', table, operations('a', 'b', 'c', 'd'))
    assert rows == {('u1', name): {'RowKey': name} for name in 'abcd'}


def test_a_missing_row_and_a_failed_read_keep_their_meaning():
    table = Table({'a': {'RowKey': 'a'}, 'c': RuntimeError('storage down')})
    prefetched = automatic._prefetch_old_rows('metadata', table, operations('a', 'b', 'c'))
    results = {name: automatic.mutation_targets('metadata', table, 'update',
                                                {'PartitionKey': 'u1', 'RowKey': name, 'rating': 1}, {}, prefetched)
               for name in 'abc'}
    assert [results[name][2] for name in 'abc'] == [False, False, True]  # only the failed read is uncertain
    assert sorted(table.reads) == ['a', 'b', 'c']  # nothing is read a second time


def test_key_only_sources_and_single_writes_read_nothing_ahead():
    table = Table({})
    assert automatic._prefetch_old_rows('person', table, operations('a', 'b')) == {}
    assert automatic._prefetch_old_rows('metadata', table, operations('a')) == {}
    assert table.reads == []
