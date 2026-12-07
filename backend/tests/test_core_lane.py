import threading
import time

import pytest

import core_lane


def write_cgroup(root, *, usage_usec, throttled=0, cpu_max='50000 100000', memory_current=100, memory_max=1000):
    (root / 'cpu.stat').write_text(f'usage_usec {usage_usec}\nnr_throttled {throttled}\n')
    (root / 'cpu.max').write_text(cpu_max + '\n')
    (root / 'memory.current').write_text(f'{memory_current}\n')
    (root / 'memory.max').write_text(f'{memory_max}\n')


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def make_load(tmp_path, clock):
    return core_lane.Load(root=str(tmp_path), clock=clock)


def test_load_is_not_busy_without_cgroup_files(tmp_path):
    assert core_lane.Load(root=str(tmp_path / 'missing')).is_busy() is False


def test_load_busy_when_cpu_above_share_of_limit(tmp_path):
    clock = Clock()
    load = make_load(tmp_path, clock)
    write_cgroup(tmp_path, usage_usec=0)
    assert load.is_busy() is False            # first sample has nothing to compare with
    clock.now += 10
    write_cgroup(tmp_path, usage_usec=4_000_000)   # 0.4 core over 10 s of a 0.5 core limit = 80%
    assert load.is_busy() is True
    clock.now += 10
    write_cgroup(tmp_path, usage_usec=4_000_000 + 2_000_000)   # 0.2 core = 40%
    assert load.is_busy() is False


def test_load_busy_when_cpu_was_throttled(tmp_path):
    clock = Clock()
    load = make_load(tmp_path, clock)
    write_cgroup(tmp_path, usage_usec=0, throttled=0)
    load.is_busy()
    clock.now += 10
    write_cgroup(tmp_path, usage_usec=1000, throttled=3)
    assert load.is_busy() is True


def test_load_busy_when_memory_high(tmp_path):
    write_cgroup(tmp_path, usage_usec=0, memory_current=800, memory_max=1000)
    assert make_load(tmp_path, Clock()).is_busy() is True


def test_load_ignores_unlimited_cpu_and_memory(tmp_path):
    clock = Clock()
    load = make_load(tmp_path, clock)
    write_cgroup(tmp_path, usage_usec=0, cpu_max='max 100000', memory_max='max')
    load.is_busy()
    clock.now += 10
    write_cgroup(tmp_path, usage_usec=9_000_000, cpu_max='max 100000', memory_max='max')
    assert load.is_busy() is False


def test_lock_has_one_holder_and_frees_on_release(tmp_path):
    path = str(tmp_path / 'lane.lock')
    first, second = core_lane.LeaderLock(path), core_lane.LeaderLock(path)
    assert first.acquire() is True
    assert first.acquire() is True        # a holder asks again and keeps it
    assert second.acquire() is False
    first.release()
    assert second.acquire() is True
    second.release()


class FakeLoad:
    def __init__(self, busy_for=0):
        self.busy_for = busy_for
        self.calls = 0

    def is_busy(self):
        self.calls += 1
        return self.calls <= self.busy_for


def consumer(poll, *, load=None, lock=None, sleeps=None, clock=None):
    sleeps = [] if sleeps is None else sleeps
    return core_lane.Consumer(
        poll, load=load or FakeLoad(), lock=lock or core_lane.LeaderLock('/dev/null.unused'),
        sleep=sleeps.append, clock=clock or Clock())


class AlwaysLock:
    def acquire(self):
        return True

    def release(self):
        pass


class NeverLock(AlwaysLock):
    def acquire(self):
        return False


def test_run_once_takes_a_message_when_core_has_room():
    seen = []
    worker = consumer(lambda: seen.append(core_lane.chunk_scale.get()) or True, lock=AlwaysLock())
    assert worker.run_once() is True
    assert seen == [1.0]
    assert core_lane.chunk_scale.get() == 1.0


def test_run_once_takes_nothing_without_the_lock():
    polled = []
    worker = consumer(lambda: polled.append(1) or True, lock=NeverLock())
    assert worker.run_once() is False
    assert polled == []


def test_run_once_backs_off_while_busy_then_runs():
    sleeps, polled = [], []
    worker = consumer(lambda: polled.append(1) or True, load=FakeLoad(busy_for=3), lock=AlwaysLock(), sleeps=sleeps)
    assert worker.run_once() is True
    assert sleeps == [2.0, 4.0, 8.0]
    assert polled == [1]


def test_backoff_stops_growing_at_sixteen_seconds():
    sleeps = []
    worker = consumer(lambda: True, load=FakeLoad(busy_for=6), lock=AlwaysLock(), sleeps=sleeps)
    worker.run_once()
    assert sleeps == [2.0, 4.0, 8.0, 16.0, 16.0, 16.0]


def test_after_the_maximum_wait_the_message_runs_with_small_chunks(monkeypatch):
    monkeypatch.setattr(core_lane, 'MAX_WAIT_SECONDS', 30)
    clock = Clock()
    sleeps, scales = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds

    worker = core_lane.Consumer(lambda: scales.append(core_lane.chunk_scale.get()) or True,
                                load=FakeLoad(busy_for=10 ** 6), lock=AlwaysLock(), sleep=sleep, clock=clock)
    assert worker.run_once() is True
    assert scales == [core_lane.FORCED_CHUNK_SCALE]
    assert sum(sleeps) >= 30
    assert core_lane.chunk_scale.get() == 1.0
    assert core_lane.scaled_chunk(200) == 200


def test_scaled_chunk_never_goes_below_one():
    token = core_lane.chunk_scale.set(core_lane.FORCED_CHUNK_SCALE)
    try:
        assert core_lane.scaled_chunk(200) == 50
        assert core_lane.scaled_chunk(2) == 1
    finally:
        core_lane.chunk_scale.reset(token)


def test_stop_ends_the_wait_and_takes_no_message():
    polled = []
    worker = core_lane.Consumer(lambda: polled.append(1) or True, load=FakeLoad(busy_for=10 ** 6), lock=AlwaysLock())
    result = []
    thread = threading.Thread(target=lambda: result.append(worker.run_once()))
    thread.start()
    time.sleep(0.05)
    assert worker.stop(timeout=0.1) is True    # no thread was started; the wait still ends
    thread.join(5)
    assert result == [False]
    assert polled == []


def test_started_thread_stops_after_the_message_in_hand(monkeypatch):
    monkeypatch.setattr(core_lane, 'POLL_SECONDS', 0.01)
    started, release, polled = threading.Event(), threading.Event(), []

    def poll():
        polled.append(1)
        started.set()
        release.wait(5)
        return True

    worker = core_lane.Consumer(poll, load=FakeLoad(), lock=AlwaysLock())
    worker.start()
    assert started.wait(5)
    release.set()
    assert worker.stop(timeout=5) is True
    assert polled == [1]


def test_stop_reports_a_message_that_does_not_finish():
    started, release = threading.Event(), threading.Event()

    def poll():
        started.set()
        release.wait(5)
        return True

    worker = core_lane.Consumer(poll, load=FakeLoad(), lock=AlwaysLock())
    worker.start()
    assert started.wait(5)
    assert worker.stop(timeout=0.05) is False
    release.set()
    worker._thread.join(5)


def test_a_failed_poll_does_not_end_the_thread(monkeypatch):
    monkeypatch.setattr(core_lane, 'POLL_SECONDS', 0.01)
    calls = []

    def poll():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('storage down')
        return False

    worker = core_lane.Consumer(poll, load=FakeLoad(), lock=AlwaysLock())
    worker.start()
    deadline = time.time() + 5
    while len(calls) < 3 and time.time() < deadline:
        time.sleep(0.01)
    assert worker.stop(timeout=5) is True
    assert len(calls) >= 3


def test_start_does_nothing_outside_the_core_role(monkeypatch):
    monkeypatch.setattr(core_lane, '_consumer', None)
    monkeypatch.setenv('APP_ROLE', 'cluster')
    assert core_lane.start(object()) is None


def test_start_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(core_lane, '_consumer', None)
    monkeypatch.setenv('APP_ROLE', 'core')
    monkeypatch.setenv('CORE_LANE_CONSUMER', 'off')
    assert core_lane.start(object()) is None


def test_start_wires_the_poll_to_the_core_lane_queues(monkeypatch):
    monkeypatch.setattr(core_lane, '_consumer', None)
    monkeypatch.setattr(core_lane.atexit, 'register', lambda fn: None)
    monkeypatch.setenv('APP_ROLE', 'core')
    monkeypatch.setattr(core_lane, 'LOCK_PATH', '/dev/null.unused')
    created, polled = [], []

    class Queue:
        def __init__(self, name):
            self.name = name

        def create_queue(self):
            created.append(self.name)

    class Service:
        def get_queue_client(self, name):
            return Queue(name)

    class FakeApp:
        queue_service_client = Service()

        @staticmethod
        def _poll_clustering_queue_once(queue, name, retries, deadletter):
            polled.append((queue.name, name, retries, deadletter.name))
            return False

    monkeypatch.setattr(core_lane, 'POLL_SECONDS', 0.01)
    monkeypatch.setattr(core_lane, 'Consumer', lambda poll: core_lane_consumer(poll))

    def core_lane_consumer(poll):
        poll()
        return type('Stub', (), {'start': lambda self: None, 'stop': lambda self, timeout=0: True})()

    assert core_lane.start(FakeApp) is not None
    assert created == [core_lane.QUEUE_NAME, core_lane.DEADLETTER_QUEUE_NAME]
    assert polled == [(core_lane.QUEUE_NAME, core_lane.QUEUE_NAME, core_lane.MAX_RETRIES,
                       core_lane.DEADLETTER_QUEUE_NAME)]
    monkeypatch.setattr(core_lane, '_consumer', None)
