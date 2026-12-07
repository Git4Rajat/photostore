"""Deleting many hash-index rows costs one transaction per group of 99 plus one epoch marker, not one
marker-and-delete transaction per photo."""
import upload_hash_snapshot as snapshots
from tests.fakes import FakeTable

USER = 'u1'


def _table(hashes):
    table = FakeTable()
    for file_hash in hashes:
        table.upsert_entity({'PartitionKey': USER, 'RowKey': file_hash})
    return table


def test_a_group_is_one_transaction_with_one_marker():
    hashes = [f'h{i}' for i in range(5)]
    table = _table(hashes)
    snapshots.delete_hashes(table, USER, hashes)
    assert len(table.submit_transaction_calls) == 1
    ops = table.submit_transaction_calls[0]
    assert [op[0] for op in ops] == ['upsert'] + ['delete'] * 5
    assert not any((USER, h) in table.rows for h in hashes)
    assert (USER, snapshots.DELETE_EPOCH_ROW) in table.rows


def test_groups_are_capped_and_duplicates_dropped():
    hashes = [f'h{i}' for i in range(100)]
    table = _table(hashes)
    snapshots.delete_hashes(table, USER, hashes + hashes[:3] + [''])
    assert [len(call) for call in table.submit_transaction_calls] == [100, 2]


def test_a_gone_row_falls_back_to_the_per_row_path():
    table = _table(['a', 'c'])
    snapshots.delete_hashes(table, USER, ['a', 'b', 'c'])
    assert not any((USER, h) in table.rows for h in ('a', 'c'))
    assert (USER, snapshots.DELETE_EPOCH_ROW) in table.rows
