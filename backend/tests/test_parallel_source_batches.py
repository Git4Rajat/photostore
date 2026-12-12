"""Bulk writes send their transactions side by side under one coverage reservation per library and kind."""
import threading

import automatic_index_updates as automatic
import app
import storage_utils as su
from azure.data.tables import UpdateMode
from tests.test_automatic_index_updates import Table, runtime  # noqa: F401 - fixture


class Source(Table):
    """Counts how many transactions are in flight together; fails any batch that touches `poison`."""

    def __init__(self, coverage, *, together=1, poison=''):
        super().__init__()
        self.coverage = coverage
        self.poison = poison
        self.barrier = threading.Barrier(together) if together > 1 else None
        self.lock = threading.Lock()
        self.seen_before_write = []

    def submit_transaction(self, operations, **kwargs):
        operations = list(operations)
        if self.barrier is not None:
            self.barrier.wait(timeout=5)  # raises when the batches are sent one at a time
        with self.lock:
            registered = {row.get('sourceId') for row in self.coverage.rows.values() if row.get('sourceId')}
            self.seen_before_write.append(all(op[1]['RowKey'] in registered for op in operations))
            if any(op[1]['RowKey'] == self.poison for op in operations):
                raise RuntimeError('refused')
            super().submit_transaction(operations, **kwargs)


def _batches(groups=4, rows=3):
    return [[('upsert', {'PartitionKey': 'owner', 'RowKey': f'g{g}-{r}.jpg', 'filename': 'x'},
              {'mode': UpdateMode.MERGE}) for r in range(rows)] for g in range(groups)]


def _reservations(coverage):
    return [row for row in coverage.rows.values() if str(row.get('RowKey', '')).startswith('res-')]


def _control(coverage):
    return coverage.rows[(automatic.partition('owner', 'lexical_artifact'), automatic.CONTROL)]


def _tracked(source):
    return su.track_index_source_table(source, 'metadata')


def test_batches_go_together_after_all_ids_are_registered(runtime):
    coverage = runtime.dirty
    source = Source(coverage, together=4)
    assert _tracked(source).submit_transactions(_batches(), workers=4) == [None] * 4
    assert source.seen_before_write == [True] * 4
    assert len(source.rows) == 12
    begins = [call for call in coverage.submit_transaction_calls
              if any(op[0] == 'upsert' and str(op[1]['RowKey']).startswith('res-') for op in call)]
    assert len(begins) == len({op[1]['PartitionKey'] for call in begins for op in call})  # one per kind
    assert not _reservations(coverage)
    assert _control(coverage)['active'] == 0


def test_one_refused_batch_is_reported_and_the_others_commit(runtime):
    source = Source(runtime.dirty, together=2, poison='g1-0.jpg')
    errors = _tracked(source).submit_transactions(_batches(groups=2), workers=2)
    assert errors[0] is None and isinstance(errors[1], RuntimeError)
    assert [key for _, key in source.rows] and all(key.startswith('g0-') for _, key in source.rows)
    assert _control(runtime.dirty)['active'] == 0
    assert _control(runtime.dirty)['fullRequired'] is True


def test_one_worker_sends_batches_one_at_a_time(runtime):
    source = Source(runtime.dirty)
    assert _tracked(source).submit_transactions(_batches(groups=2), workers=1) == [None, None]
    assert len(source.submit_transaction_calls) == 2


def test_a_fence_before_the_write_fails_every_batch_without_writing(runtime, monkeypatch):
    def fenced(user):
        raise automatic.SourceBusy('fenced')

    monkeypatch.setattr(automatic, 'check_source_admission', fenced)
    source = Source(runtime.dirty)
    errors = _tracked(source).submit_transactions(_batches(groups=2), workers=2)
    assert all(isinstance(error, automatic.SourceBusy) for error in errors)
    assert not source.rows


def test_the_cache_proxy_passes_the_batches_through_and_invalidates(runtime):
    written = []
    proxy = app._InvalidatingTableClient(_tracked(Source(runtime.dirty, together=2)), written.append)
    assert proxy.submit_transactions(_batches(groups=2), workers=2) == [None, None]
    assert written == ['owner']
