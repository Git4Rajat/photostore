"""Undoing a merge writes the restored rows in transactions instead of one tracked write per row."""
import app
from tests.fakes import FakeTable

USER = 'u1'


def test_rows_are_written_in_size_bounded_single_partition_transactions():
    table = FakeTable()
    rows = [{'PartitionKey': USER, 'RowKey': f'r{n}', 'v': n} for n in range(250)]
    assert app._write_entities_in_transactions(table, rows) == 250
    assert [len(call) for call in table.submit_transaction_calls] == [100, 100, 50]
    assert len(table.rows) == 250


def test_partitions_never_share_a_transaction():
    table = FakeTable()
    rows = [{'PartitionKey': f'p{n % 3}', 'RowKey': f'r{n}'} for n in range(9)]
    app._write_entities_in_transactions(table, rows)
    assert all(len({op[1]['PartitionKey'] for op in call}) == 1 for call in table.submit_transaction_calls)
    assert len(table.rows) == 9


def test_a_failed_transaction_falls_back_to_rows():
    table = FakeTable()
    table.submit_transaction = lambda operations: (_ for _ in ()).throw(RuntimeError('race'))
    rows = [{'PartitionKey': USER, 'RowKey': f'r{n}'} for n in range(5)]
    assert app._write_entities_in_transactions(table, rows) == 5
    assert len(table.rows) == 5


def test_deleting_rows_that_are_already_gone_counts_as_done():
    table = FakeTable()
    table.upsert_entity({'PartitionKey': 'p', 'RowKey': 'a'})
    rows = [{'PartitionKey': 'p', 'RowKey': 'a'}, {'PartitionKey': 'p', 'RowKey': 'gone'}]
    assert app._write_entities_in_transactions(table, rows, operation='delete') == 2
    assert table.rows == {}
