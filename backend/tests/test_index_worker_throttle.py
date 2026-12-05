from types import SimpleNamespace

from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

import app
import index_worker_throttle as throttle


class Table:
    def __init__(self):
        self.rows, self.version = {}, 0

    def get_entity(self, pk, rk):
        if (pk, rk) not in self.rows:
            raise ResourceNotFoundError('missing')
        return _Row(self.rows[(pk, rk)], self.version)

    def create_entity(self, row):
        if (row['PartitionKey'], row['RowKey']) in self.rows:
            raise ResourceExistsError('exists')
        self.rows[(row['PartitionKey'], row['RowKey'])] = dict(row)
        self.version += 1

    def update_entity(self, row, mode=None, etag=None, match_condition=None):
        if etag != str(self.version):
            raise ResourceModifiedError('stale')
        self.rows[(row['PartitionKey'], row['RowKey'])] = dict(row)
        self.version += 1


class _Row(dict):
    def __init__(self, data, version):
        super().__init__(data)
        self.metadata = {'etag': str(version)}


def test_claim_is_shared_across_processes_until_interval_elapses():
    table, now = Table(), [1000.0]
    first = throttle.PersistedThrottle(table, 'cleanup', 900, clock=lambda: now[0])
    restarted = throttle.PersistedThrottle(table, 'cleanup', 900, clock=lambda: now[0])
    assert first.claim() == (True, None)
    now[0] += 120
    run, age = restarted.claim()
    assert run is False and age == 120
    now[0] += 780
    assert restarted.claim() == (True, None)


def test_names_are_independent():
    table = Table()
    assert throttle.PersistedThrottle(table, 'cleanup', 900).claim()[0]
    assert throttle.PersistedThrottle(table, 'recovery', 60).claim()[0]


def test_lost_race_does_not_run_twice():
    table, now = Table(), [0.0]
    t = throttle.PersistedThrottle(table, 'cleanup', 10, clock=lambda: now[0])
    t.claim()
    now[0] = 50
    real_get = table.get_entity

    def racing_get(pk, rk):
        row = real_get(pk, rk)
        table.update_entity(dict(row, lastRunAt=49), etag=str(table.version))
        return row
    table.get_entity = racing_get
    assert t.claim()[0] is False


def test_storage_failure_fails_open_and_no_table_always_runs():
    class Broken:
        def get_entity(self, *a):
            raise RuntimeError('down')
    assert throttle.PersistedThrottle(Broken(), 'x', 60).claim()[0] is True
    assert throttle.PersistedThrottle(None, 'x', 60).claim() == (True, None)


def test_align_snaps_long_delays_onto_shared_grid_and_keeps_short_ones():
    assert throttle.align_wake_delay(5, now=100, grid=30) == 5
    assert throttle.align_wake_delay(40, now=100, grid=30) == 50   # due 140 -> 150
    assert throttle.align_wake_delay(40, now=110, grid=30) == 40   # due 150 already on grid
    assert throttle.align_wake_delay(0, now=100, grid=30) == 0
    assert throttle.align_wake_delay(45, now=100, grid=0) == 45
    due = {100 + throttle.align_wake_delay(d, now=100, grid=30) for d in (31, 40, 60, 49)}
    assert due == {150, 180}


def _run_worker(monkeypatch, passes, table):
    """passes: one of 'idle' | 'main' | 'hop' per loop iteration."""
    import index_ownership
    clock, sweeps, state = SimpleNamespace(now=0), [], SimpleNamespace(i=0)

    class Stop:
        def is_set(self):
            return state.i >= len(passes)

        def wait(self, seconds):
            pass

        def set(self):
            state.i = len(passes)
    queue = SimpleNamespace(create_queue=lambda: None)

    def poll(q, name, *a, **kw):
        kind = passes[state.i]
        if name == 'maintenance':
            hit = kind == 'main'
        else:
            hit = kind == 'hop'
            if not hit:
                state.i += 1
                clock.now += 61
        if name == 'maintenance' and hit or name == 'deferred' and hit:
            state.i += 1
            clock.now += 61
        return hit
    monkeypatch.setattr(app.threading, 'Event', Stop)
    monkeypatch.setattr(app.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(app.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(index_ownership, 'require_catalog_owner', lambda: None)
    monkeypatch.setattr(app, 'INDEX_MAINTENANCE_QUEUE_NAME', 'maintenance')
    monkeypatch.setattr(app, 'INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME', 'deferred')
    monkeypatch.setattr(app, 'queue_service_client', SimpleNamespace(get_queue_client=lambda n: queue))
    monkeypatch.setattr(app, 'index_maintenance_queue_client', queue)
    monkeypatch.setattr(app, 'index_maintenance_deferred_queue_client', queue)
    monkeypatch.setattr(app, 'jobs_table_client', table)
    monkeypatch.setattr(app, '_poll_clustering_queue_once', poll)
    monkeypatch.setattr(app, 'recover_pending_index_work', lambda **kw: sweeps.append(kw['cleanup']))
    app.run_index_worker.__wrapped__()
    return sweeps


def test_restart_inside_cleanup_interval_skips_gc(monkeypatch):
    import time
    table = Table()
    table.create_entity(dict(PartitionKey=throttle.PARTITION, RowKey='cleanup', lastRunAt=time.time() - 30))
    # Recovery still runs on this cold start; only the GC sweep is held back.
    assert _run_worker(monkeypatch, ['idle'], table) == [False]


def test_cold_start_with_no_stamp_runs_gc_once(monkeypatch):
    assert _run_worker(monkeypatch, ['idle'], Table()) == [True]


def test_hop_only_pass_skips_recovery(monkeypatch):
    # The hop pass forwards a message; recovery runs on the pass that does real work.
    assert _run_worker(monkeypatch, ['hop', 'main'], None) == [True]


def test_deferred_wakeups_are_aligned_when_enabled(monkeypatch):
    sent = []
    queue = SimpleNamespace(send_message=lambda body, visibility_timeout=None: sent.append(visibility_timeout))
    monkeypatch.setenv('WAKE_DELAY_ALIGN_SECONDS', '30')
    monkeypatch.setattr(throttle.time, 'time', lambda: 100.0)
    monkeypatch.setattr(app, 'index_maintenance_deferred_queue_client', queue)
    monkeypatch.setattr(app, '_upsert_job_status', lambda *a, **kw: None)
    app._send_index_wakeup('lib', 'full', 'r1', 40)
    app._send_index_wakeup('lib2', 'full', 'r2', 49)
    app._send_index_wakeup('lib3', 'full', 'r3', 5)
    assert sent == [50, 50, 5]
