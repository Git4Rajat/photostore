"""Queue consumer that runs core-lane jobs on a thread inside core.

Core-lane messages are the short queued jobs (see docs/job-size-policy.md). Core is small, so the consumer
yields to browsing: it reads the container's CPU and memory use and takes no message while core is busy.
One thread per replica runs it (a file lock picks the gunicorn worker). A stop event ends it cleanly when
gunicorn recycles the worker or the replica scales down.
"""
import atexit
import contextvars
import fcntl
import logging
import os
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

QUEUE_NAME = os.getenv('CORE_LANE_QUEUE_NAME', 'photostore-core-lane')
DEADLETTER_QUEUE_NAME = os.getenv('CORE_LANE_DEADLETTER_QUEUE_NAME', 'photostore-core-lane-deadletter')
MAX_RETRIES = int(os.getenv('CORE_LANE_MAX_RETRIES', '30'))
POLL_SECONDS = float(os.getenv('CORE_LANE_POLL_SECONDS', '5'))
CPU_BUSY = float(os.getenv('CORE_LANE_CPU_BUSY', '0.6'))
MEMORY_BUSY = float(os.getenv('CORE_LANE_MEMORY_BUSY', '0.75'))
BACKOFF_SECONDS = (2.0, 4.0, 8.0, 16.0)
MAX_WAIT_SECONDS = float(os.getenv('CORE_LANE_MAX_WAIT_SECONDS', '300'))
STOP_JOIN_SECONDS = float(os.getenv('CORE_LANE_STOP_JOIN_SECONDS', '35'))
# A message taken after the maximum wait runs with chunks of this share of the normal size.
FORCED_CHUNK_SCALE = 0.25
LOCK_PATH = os.getenv('CORE_LANE_LOCK_PATH', '/tmp/photostore-core-lane.lock')
CGROUP_ROOT = '/sys/fs/cgroup'

# Runners read this to size a chunk: 1.0 normally, FORCED_CHUNK_SCALE after the maximum wait.
chunk_scale: contextvars.ContextVar = contextvars.ContextVar('core_lane_chunk_scale', default=1.0)


def scaled_chunk(size: int) -> int:
    return max(1, int(size * chunk_scale.get()))


class Load:
    """Replica-wide CPU and memory use from the container's cgroup files.

    Busy means: CPU above `CPU_BUSY` of its limit over the time since the last sample, or the CPU was
    throttled in that time, or memory above `MEMORY_BUSY` of its limit. A missing file reads as not busy
    (a laptop has no cgroup), so a dev run never waits.
    """

    def __init__(self, root: str = CGROUP_ROOT, clock: Callable[[], float] = time.monotonic):
        self.root = root
        self.clock = clock
        self._last: Optional[tuple] = None  # (time, usage_usec, throttled)

    def _read(self, name: str) -> Optional[str]:
        try:
            with open(os.path.join(self.root, name)) as handle:
                return handle.read()
        except OSError:
            return None

    def _cpu_stat(self) -> Optional[dict]:
        text = self._read('cpu.stat')
        if text is None:
            return None
        stat = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                stat[parts[0]] = int(parts[1])
        return stat

    def _cpu_limit_cores(self) -> Optional[float]:
        text = self._read('cpu.max')
        parts = (text or '').split()
        if len(parts) != 2 or parts[0] == 'max' or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        return int(parts[0]) / int(parts[1])

    def _memory_fraction(self) -> Optional[float]:
        current, limit = self._read('memory.current'), (self._read('memory.max') or '').strip()
        if current is None or not limit.isdigit() or int(limit) <= 0:
            return None
        return int(current.strip() or 0) / int(limit)

    def is_busy(self) -> bool:
        memory = self._memory_fraction()
        if memory is not None and memory > MEMORY_BUSY:
            return True
        stat, cores = self._cpu_stat(), self._cpu_limit_cores()
        if stat is None or cores is None or 'usage_usec' not in stat:
            return False
        now, usage, throttled = self.clock(), stat['usage_usec'], stat.get('nr_throttled', 0)
        last, self._last = self._last, (now, usage, throttled)
        if last is None or now <= last[0]:
            return False
        used = (usage - last[1]) / 1e6 / (now - last[0])
        return throttled > last[2] or used > CPU_BUSY * cores


class LeaderLock:
    """One holder per replica: a non-blocking file lock. The system frees it when the process exits."""

    def __init__(self, path: str = LOCK_PATH):
        self.path = path
        self._handle = None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        try:
            handle = open(self.path, 'a+')
        except OSError:
            return False
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                handle.close()


class Consumer:
    """Takes one message at a time while the lock is held and core has room."""

    def __init__(self, poll: Callable[[], bool], *, load: Optional[Load] = None, lock: Optional[LeaderLock] = None,
                 sleep: Optional[Callable[[float], None]] = None, clock: Callable[[], float] = time.monotonic):
        self._poll = poll
        self._load = load or Load()
        self._lock = lock or LeaderLock()
        self._stop = threading.Event()
        self._sleep = sleep or (lambda seconds: self._stop.wait(seconds))
        self._clock = clock
        self._thread: Optional[threading.Thread] = None
        self.waited_for_room = 0

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def _wait_for_room(self) -> Optional[bool]:
        """Wait while core is busy. None: stop. False: room. True: waited the maximum, run a small chunk."""
        started, step = self._clock(), 0
        while not self._stop.is_set():
            if not self._load.is_busy():
                return False
            waited = self._clock() - started
            if waited >= MAX_WAIT_SECONDS:
                logger.info('core lane: busy for %.0f s, taking the message with small chunks', waited)
                return True
            delay = BACKOFF_SECONDS[min(step, len(BACKOFF_SECONDS) - 1)]
            step += 1
            self.waited_for_room += 1
            logger.info('core lane: core is busy, waiting %.0f s', delay)
            self._sleep(delay)
        return None

    def run_once(self) -> bool:
        """One pass. Returns whether a message was handled."""
        if self._stop.is_set() or not self._lock.acquire():
            return False
        forced = self._wait_for_room()
        if forced is None:
            return False
        token = chunk_scale.set(FORCED_CHUNK_SCALE if forced else 1.0)
        try:
            return bool(self._poll())
        finally:
            chunk_scale.reset(token)

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    handled = self.run_once()
                except Exception:
                    logger.exception('core lane: poll failed')
                    handled = False
                if not handled:
                    self._sleep(POLL_SECONDS)
        finally:
            self._lock.release()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name='core-lane', daemon=True)
        self._thread.start()

    def stop(self, timeout: float = STOP_JOIN_SECONDS) -> bool:
        """Ask the thread to end and wait for it. False when the message in hand did not finish in time."""
        self._stop.set()
        thread = self._thread
        if thread is None:
            self._lock.release()
            return True
        thread.join(timeout)
        return not thread.is_alive()


_consumer: Optional[Consumer] = None


def start(app_module) -> Optional[Consumer]:
    """Start the consumer in a core worker. Other roles and a repeat call do nothing."""
    global _consumer
    if _consumer is not None or os.getenv('APP_ROLE', 'core').strip().lower() not in ('', 'core'):
        return _consumer
    if os.getenv('CORE_LANE_CONSUMER', 'on').strip().lower() in ('0', 'off', 'false', 'no'):
        return None
    service = getattr(app_module, 'queue_service_client', None)
    if service is None:
        app_module._init_storage_clients()
        service = getattr(app_module, 'queue_service_client', None)
    if service is None:
        logger.warning('core lane: no queue service, consumer not started')
        return None
    queue = service.get_queue_client(QUEUE_NAME)
    deadletter = service.get_queue_client(DEADLETTER_QUEUE_NAME)
    for client in (queue, deadletter):
        try:
            client.create_queue()
        except Exception:
            pass  # the poll creates the queue again if it is missing

    def poll() -> bool:
        return app_module._poll_clustering_queue_once(queue, QUEUE_NAME, MAX_RETRIES, deadletter)

    _consumer = Consumer(poll)
    atexit.register(_stop_at_exit)
    _consumer.start()
    return _consumer


def _stop_at_exit() -> None:
    consumer = _consumer
    if consumer is not None and not consumer.stop():
        logger.warning('core lane: a message was still running at shutdown; it returns to the queue')
