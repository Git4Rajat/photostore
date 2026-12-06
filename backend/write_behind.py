"""Write-behind for bulk edits: acknowledge in microseconds, apply in the background.

With WRITE_BEHIND_ENABLED on, a merge, undo, delete, rate or set-date request is answered from
memory: the handler checks the session token's signature and expiry (CPU only), validates the body
shape, queues the request and returns the response the route would have returned on success. A
background thread then replays the very same request through the normal Flask dispatch, so the
account, token-version, revocation, membership and suspension checks and all the route logic run
exactly as before -- just after the response instead of before it.

What this trades away, on purpose:
  * an accepted request lives only in this process until applied; a crash or hard kill loses it
    (SIGTERM drains first),
  * a failure after the 2xx (person gone, library stopped, storage error) cannot reach the caller;
    it is logged and listed by GET /api/write-behind/status,
  * other replicas do not see queued work, only requests served by this process wait for it.

Requests from the same library apply in arrival order, and any other API request from that library
waits (bounded) for its queued work first, so a refresh right after an edit reads the edit.
"""
import atexit
import collections
import logging
import os
import threading
import time
import uuid
from typing import Callable, Deque, Dict, List, Optional

logger = logging.getLogger(__name__)

ENABLED = os.getenv('WRITE_BEHIND_ENABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')
WORKERS = max(1, int(os.getenv('WRITE_BEHIND_WORKERS', '4')))
PER_LIBRARY_CAP = max(1, int(os.getenv('WRITE_BEHIND_MAX_PENDING', '200')))
BARRIER_SECONDS = max(0.0, float(os.getenv('WRITE_BEHIND_BARRIER_SECONDS', '1.5')))
DRAIN_SECONDS = max(0.0, float(os.getenv('WRITE_BEHIND_DRAIN_SECONDS', '20')))
REPLAY_ENVIRON_KEY = 'photostore.write_behind_replay'
_FAILURES_KEPT = 50
# Status polls and housekeeping never read what an edit changes, so they never wait for one.
_NO_BARRIER_PREFIXES = (
    '/api/library/mine', '/api/photos/index-status', '/api/processing', '/api/activity',
    '/api/upload-sessions', '/api/perf', '/api/system/perf', '/api/write-behind', '/api/index-events',
    '/api/tools/reconcile', '/api/auth',
)


class WriteBehindQueue:
    """Ordered per key, parallel across keys."""

    def __init__(self, workers: int = WORKERS):
        self._lock = threading.Condition()
        self._pending: Dict[str, Deque[Callable[[], None]]] = {}
        self._running: set = set()
        self._ready: Deque[str] = collections.deque()
        self._count = 0
        self._stopping = False
        self._failures: Deque[dict] = collections.deque(maxlen=_FAILURES_KEPT)
        self._threads: List[threading.Thread] = []
        self._workers = workers
        self._started = False

    def _ensure_started(self) -> None:
        if self._started:
            return
        for index in range(self._workers):
            thread = threading.Thread(target=self._loop, name=f'write-behind-{index}', daemon=True)
            thread.start()
            self._threads.append(thread)
        self._started = True

    def submit(self, key: str, job: Callable[[], None]) -> bool:
        """False when the key already has PER_LIBRARY_CAP queued: the caller then runs the request
        in the foreground, which is the back-pressure."""
        with self._lock:
            if self._stopping:
                return False
            queue = self._pending.setdefault(key, collections.deque())
            if len(queue) >= PER_LIBRARY_CAP:
                return False
            queue.append(job)
            self._count += 1
            if key not in self._running and key not in self._ready:
                self._ready.append(key)
            self._ensure_started()
            self._lock.notify()
            return True

    def _loop(self) -> None:
        while True:
            with self._lock:
                while not self._ready:
                    if self._stopping and self._count == 0:
                        return
                    self._lock.wait(timeout=1.0)
                key = self._ready.popleft()
                self._running.add(key)
            try:
                while True:
                    with self._lock:
                        queue = self._pending.get(key)
                        if not queue:
                            self._pending.pop(key, None)
                            self._running.discard(key)
                            self._lock.notify_all()
                            break
                        job = queue.popleft()
                    try:
                        job()
                    except Exception:
                        logger.exception('write-behind job crashed for %s', key)
                    finally:
                        with self._lock:
                            self._count -= 1
                            self._lock.notify_all()
            except BaseException:
                with self._lock:
                    self._running.discard(key)
                raise

    def has_pending(self, key: Optional[str] = None) -> bool:
        if key is None:
            return self._count > 0
        with self._lock:
            return bool(self._pending.get(key)) or key in self._running

    def pending_count(self, key: str) -> int:
        with self._lock:
            return len(self._pending.get(key) or ()) + (1 if key in self._running else 0)

    def wait_idle(self, key: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._pending.get(key) or key in self._running:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._lock.wait(timeout=remaining)
        return True

    def drain(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._lock:
            self._stopping = True
            self._lock.notify_all()
            while self._count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._lock.wait(timeout=remaining)
        return True

    def record_failure(self, key: str, label: str, detail: str) -> None:
        with self._lock:
            self._failures.append({'at': int(time.time()), 'library': key, 'op': label, 'detail': detail[:300]})

    def failures(self, key: str) -> List[dict]:
        with self._lock:
            return [f for f in self._failures if f['library'] == key]


queue = WriteBehindQueue()
_drain_registered = False


def _drain_on_exit() -> None:
    pending = queue._count
    if pending and not queue.drain(DRAIN_SECONDS):
        logger.warning('write-behind: %s operations were still queued at shutdown', queue._count)


def _token_library(app_module) -> Optional[tuple]:
    """(account id, library id) from a validly signed, unexpired bearer token, else None. CPU only."""
    header = str(app_module.request.headers.get('Authorization', '') or '')
    if not header.lower().startswith('bearer '):
        return None
    try:
        payload = app_module.password_auth.validate_session_token(
            app_module.SESSION_SECRET, header.split(' ', 1)[1].strip())
    except Exception:
        return None
    account = str(payload.get('sub') or '').strip()
    if not account:
        return None
    return account, (str(payload.get('lib') or account).strip() or account)


def _replay(app_module, key: str, label: str, method: str, path: str, body: bytes, headers: dict, environ: dict) -> None:
    started = time.perf_counter()
    try:
        with app_module.app.test_request_context(
                path, method=method, data=body, headers=headers,
                environ_overrides={REPLAY_ENVIRON_KEY: True, **environ}):
            response = app_module.app.full_dispatch_request()
            status = response.status_code
            if status >= 400:
                queue.record_failure(key, label, f'{status} {response.get_data(as_text=True)[:200]}')
                logger.warning('write-behind %s for %s failed after acknowledgement: %s', label, key, status)
    except Exception as exc:
        queue.record_failure(key, label, f'{type(exc).__name__}: {exc}')
        logger.exception('write-behind %s for %s crashed after acknowledgement', label, key)
        return
    logger.info('write-behind applied op=%s library=%s ms=%d pending=%d', label, key,
                round((time.perf_counter() - started) * 1000), queue.pending_count(key) - 1)


def accept(app_module, label: str, response_body: dict, status: int = 200, environ: Optional[dict] = None):
    """Queue the current request for replay and return the acknowledgement, or None to let the
    request run normally (flag off, no valid token, queue full)."""
    if not ENABLED:
        return None
    identity = _token_library(app_module)
    if identity is None:
        return None
    request = app_module.request
    key = identity[1]
    body = request.get_data()
    headers = {'Authorization': request.headers.get('Authorization', ''),
               'Content-Type': request.headers.get('Content-Type', 'application/json')}
    path, method = request.path, request.method
    if not queue.submit(key, lambda: _replay(app_module, key, label, method, path, body, headers, environ or {})):
        return None
    resp = app_module.jsonify({**response_body, 'queued': True})
    resp.status_code = status
    return resp


def barrier(app_module) -> None:
    """Hold an ordinary API request until its library's queued edits are applied (bounded)."""
    if not queue.has_pending() or app_module.request.path.startswith(_NO_BARRIER_PREFIXES):
        return
    identity = _token_library(app_module)
    if identity is None or not queue.has_pending(identity[1]):
        return
    started = time.perf_counter()
    done = queue.wait_idle(identity[1], BARRIER_SECONDS)
    logger.info('write-behind barrier waited ms=%d settled=%s path=%s',
                round((time.perf_counter() - started) * 1000), done, app_module.request.path)


def new_merge_id() -> str:
    return str(uuid.uuid4())


def register_shutdown_drain() -> None:
    global _drain_registered
    if not _drain_registered:
        atexit.register(_drain_on_exit)
        _drain_registered = True
