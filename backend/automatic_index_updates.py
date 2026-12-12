"""Automatic artifact coverage, separate from the legacy catalog dirty sets.

No new Azure tables: controls and versioned dirty IDs use searchdirty; wakeups
use the existing jobs WorkStore. A manifest is NOT proof of source coverage.
Only this ledger's CAS certification after publication establishes a base.

Proof: every source writer persists an active reservation and dirty IDs BEFORE
writing, and advances the revision again AFTER writing. A builder captures an
idle revision before reads and certifies that exact ETag after publication.
An overlapping writer either makes capture busy or defeats certification; no
dirty versions are acknowledged in either case. Blob/table commits are not
atomic: a losing build may leave a stale pointer, but it cannot certify it.
The next worker rejects that pointer as a base and performs a full build.
Reservations NEVER expire: a paused writer cannot become invisible by timing
out. An orphan after SIGKILL fails closed (requires operator quiescence/repair),
not an unsafe timeout-based acknowledgement. All writers must run this code.

Explicit admin recovery: POST /api/admin/indexes/source-reservations with
action=fence arms an indefinite library admission fence and returns fenceId.
STOP/drain ALL library writers (including upload, vision, clustering, legacy
processes and paused HTTP requests) before action=prove with that fenceId,
confirm=ALL_LIBRARY_WRITERS_STOPPED, allWritersStopped=true,
noPausedRequests=true, legacyWritersStopped=true and a nonempty reason. This
is operator proof, NOT inferred from expired leases, wave policy or active=0.
The real renewable catalog lock and live maintenance claims are also checked.
action=recover resets orphan reservations to fullRequired, preserves dirty IDs,
and persists every rebuild intent BEFORE changing coverage. action=resume
explicitly releases the fence; until then source writes/builders remain blocked.
Confirmed proof also permits existing library/account purge to remove immutable
artifacts and automatic state inside the same lock, before cleanup completion.
Leave writers stopped until recovery/purge finishes; proof has no timeout.

A user-approved wipe (Clean library, deleting a library) has no operator, so it
fences, drains and attests the library itself (self_quiesced) under a
``system:`` fence it lifts when done. It never touches an operator's fence.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import wraps
import hashlib
import logging
import os
import random
import threading
import time
import uuid

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import UpdateMode

from index_work import DirtySnapshot, WorkStore, PARTITION, acknowledge_dirty, etag
from index_publication import serialize_catalog

import recent_writes
from index_updates import VECTOR_INDEX_AUTOMATIC

KINDS = ('vector', 'people_embedding', 'tag_embedding', 'lexical_artifact', 'hash')
CONTROL = '!coverage'
VERSION = 1
LIMIT = 4096
# A reservation that has not been closed for this long belongs to a writer that
# died (scale-down, rollout, crash) and would otherwise block every artifact
# build for the library forever. 0 disables reaping (operator recovery only).
STALE_RESERVATION_SECONDS = int(os.getenv('INDEX_STALE_RESERVATION_SECONDS', '7200'))
REAPED_MARKER_GRACE_SECONDS = 86400
# Per-kind bound on a certified incremental ID set; larger sets take the full path.
KIND_ID_CAPS = {'vector': 4096, 'people_embedding': 4096, 'lexical_artifact': 4096,
                'tag_embedding': 512, 'hash': 512}
TAG_PARTITION = 'index-model-tag-pending'
QUIESCENCE_PARTITION = 'index-operator-quiescence'
SCOPES = {'hash': 'dedup', 'lexical_artifact': 'lexical_artifact'}
LOG = logging.getLogger(__name__)
_QUIESCED_CLEANUP = ContextVar('quiesced_index_source_cleanup', default=None)
_WAVE_ASSIGNMENT_COVERAGE = ContextVar('wave_assignment_coverage', default=None)
_UNHANDLED = object()


@contextmanager
def quiesced_source_cleanup(user, check):
    check()
    token = _QUIESCED_CLEANUP.set((user, check))
    try:
        yield
        check()
    finally:
        _QUIESCED_CLEANUP.reset(token)


def current_cleanup_check(user):
    active = _QUIESCED_CLEANUP.get()
    return active[1] if active is not None and active[0] == user else None


def quiesced_cleanup(function):
    @wraps(function)
    def wrapped(user, *args, **kwargs):
        import storage_utils as su
        if not su.DURABLE_INDEX_UPDATES:
            return function(user, *args, **kwargs)
        from index_artifact_cleanup import artifact_catalog_serialization
        with artifact_catalog_serialization(user, storage=su) as guard:
            check = quiescence_check(user, guard=guard)
            with quiesced_source_cleanup(user, check):
                return function(user, *args, **kwargs)
    return wrapped


def _quiescence_row(user):
    import app
    if app.jobs_table_client is None:
        return None
    try:
        return app.jobs_table_client.get_entity(QUIESCENCE_PARTITION, hashlib.sha256(user.encode()).hexdigest())
    except ResourceNotFoundError:
        return None


def check_source_admission(user):
    """Indefinite operator fence; never confuse an expired lease with a drain.

    The one exception is a system fence (self_quiesced) its job never lifted
    because the worker died: past SYSTEM_FENCE_MAX_SECONDS it is removed here so
    the library does not stay closed to uploads forever. A wipe still running
    behind it then fails its own proof check rather than racing this writer."""
    import storage_utils as su
    if not su.DURABLE_INDEX_UPDATES:
        return
    row = _quiescence_row(user)
    if row is None:
        return
    if _abandoned_system_fence(row):
        LOG.warning('Lifting abandoned %s fence for library=%r', row.get('operator'), user)
        _delete_fence(row)
        return
    raise SourceBusy('Library writers fenced for operator quiescence')


def _check_publication_claims(user):
    """No live maintenance claim for this library. Every work row carries its libraryId (WorkStore.request
    and claim write it), so one query per partition answers what used to take a point read per scope:
    2 calls instead of 30, and a clean rechecks this once per round of writes."""
    import app
    from index_work import PARTITION
    if app.jobs_table_client is None:
        raise RuntimeError('Quiescence work storage unavailable')
    now = time.time()
    for pk in (PARTITION, TAG_PARTITION):
        rows = app.jobs_table_client.query_entities(
            f"PartitionKey eq '{pk}' and libraryId eq '{user.replace(chr(39), chr(39) * 2)}'",
            select=['libraryId', 'leaseUntil'])
        for row in rows:
            if row.get('libraryId') == user and float(row.get('leaseUntil') or 0) > now:
                raise SourceBusy('Live maintenance claim prevents quiesced recovery')


def operator_fence(user, *, operator, reason):
    import app
    if not operator or not reason or app.jobs_table_client is None:
        raise ValueError('Authenticated operator, reason and jobs storage required')
    existing = _quiescence_row(user)
    if existing is None:
        row = dict(PartitionKey=QUIESCENCE_PARTITION, RowKey=hashlib.sha256(user.encode()).hexdigest(),
                   libraryId=user, fenceId=uuid.uuid4().hex, operator=operator,
                   reason=reason, proven=False)
        try:
            app.jobs_table_client.create_entity(row)
        except ResourceExistsError:
            pass
        existing = _quiescence_row(user)
    return dict(fenceId=existing['fenceId'], proven=bool(existing.get('proven')))


def operator_prove(user, fence_id, *, guard, operator, reason, all_writers_stopped,
                   no_paused_requests, legacy_writers_stopped):
    import app
    from index_publication import require_catalog_guard
    require_catalog_guard(user, guard)
    guard.check()
    if not (operator and reason and all_writers_stopped is True and
            no_paused_requests is True and legacy_writers_stopped is True):
        raise ValueError('Explicit all-writer quiescence proof required')
    row = _quiescence_row(user)
    if row is None or row.get('fenceId') != fence_id:
        raise SourceBusy('Operator fence changed or missing')
    _check_publication_claims(user)
    guard.check()
    app.jobs_table_client.update_entity(dict(row, proven=True, operator=operator, reason=reason,
        proofId=uuid.uuid4().hex, provenAt=time.time()), **_cas(row))
    return dict(fenceId=fence_id, proven=True)


def quiescence_check(user, *, guard, fence_id=None):
    """Return a rechecked proof callback; caller MUST hold the real catalog lock."""
    from index_publication import require_catalog_guard
    require_catalog_guard(user, guard)
    guard.check()
    row = _quiescence_row(user)
    if (row is None or row.get('libraryId') != user or row.get('proven') is not True
            or not row.get('proofId') or (fence_id is not None and row['fenceId'] != fence_id)):
        raise SourceBusy('Explicit operator all-writer quiescence proof required')
    version = etag(row)
    if not version or version == '*':
        raise RuntimeError('Quiescence proof requires genuine ETags')

    def check():
        guard.check()
        live = _quiescence_row(user)
        if live is None or etag(live) != version or live.get('proofId') != row['proofId']:
            raise SourceBusy('Operator quiescence proof changed')
        _check_publication_claims(user)
        guard.check()
    check()
    return check


def recover_quiesced_source_reservations(user, *, guard, fence_id):
    import app
    check = quiescence_check(user, guard=guard, fence_id=fence_id)
    store = configured_store()
    recovered = []
    orphaned_reservations = {}
    for kind in KINDS:
        check()
        # The durable wakeup ledger precedes coverage reset. Crash at any step
        # leaves the fence + IDs + intent, never a silently clean artifact.
        work = WorkStore(app.jobs_table_client, partition=TAG_PARTITION if kind == 'tag_embedding'
                         else PARTITION)
        if kind != 'vector' or VECTOR_INDEX_AUTOMATIC:
            work.request(user, SCOPES.get(kind, kind))
        pk = partition(user, kind)
        cleaned = []
        try:
            raw_entities = store.table.query_entities(f"PartitionKey eq '{pk}' and RowKey ne '{CONTROL}'")
            res_entities = [r for r in raw_entities if str(r.get('RowKey', '')).startswith('res-')]
            for res in res_entities:
                cleaned.append({
                    'reservationId': res.get('reservationId'),
                    'owner': res.get('owner'),
                    'operation': res.get('operation'),
                    'startedAt': res.get('startedAt'),
                    'idsCount': res.get('idsCount'),
                })
                try:
                    store.table.delete_entity(pk, res['RowKey'])
                except Exception:
                    pass
        except Exception:
            pass
        if cleaned:
            orphaned_reservations[kind] = cleaned
            LOG.info(f"Recovered orphaned reservations for library={user!r}, kind={kind}: {cleaned}")
        store._change(user, kind, lambda row: row.update(active=0, fullRequired=True,
                                                       base='', coveredRevision=''))
        recovered.append(kind)
    check()
    result = dict(recovered=recovered, fenceId=fence_id, writersFenced=True)
    if orphaned_reservations:
        result['orphanedReservations'] = orphaned_reservations
    return result


def resume_quiesced_sources(user, *, guard, fence_id):
    import app
    check = quiescence_check(user, guard=guard, fence_id=fence_id)
    row = _quiescence_row(user)
    check()
    app.jobs_table_client.delete_entity(row['PartitionKey'], row['RowKey'], etag=etag(row),
                                       match_condition=MatchConditions.IfNotModified)
    guard.check()
    return dict(fenceId=fence_id, writersFenced=False)


class SourceBusy(RuntimeError):
    """An active source writer is not a failed build or a poison job."""


class OperatorFenced(SourceBusy):
    """An administrator's fence is up and not yet proven; a wipe must not take it over."""


class QuiescenceTimeout(SourceBusy):
    """Writers or index builds were still running when a wipe gave up waiting for them."""


# A user-approved library wipe (Clean library, deleting a library) has no
# operator to attest that writers stopped, so it proves that itself: see
# self_quiesced. Its fences are marked with this operator prefix.
SYSTEM_OPERATOR_PREFIX = 'system:'
SELF_QUIESCE_WAIT_SECONDS = float(os.getenv('INDEX_SELF_QUIESCE_WAIT_SECONDS', '300'))
SELF_QUIESCE_POLL_SECONDS = 5.0
SYSTEM_FENCE_MAX_SECONDS = float(os.getenv('INDEX_SYSTEM_FENCE_MAX_SECONDS', '21600'))


def _is_system_fence(row):
    return str(row.get('operator') or '').startswith(SYSTEM_OPERATOR_PREFIX)


def _abandoned_system_fence(row, now=None):
    if not _is_system_fence(row) or SYSTEM_FENCE_MAX_SECONDS <= 0:
        return False
    started = float(row.get('fencedAt') or 0)
    return bool(started) and (time.time() if now is None else now) - started > SYSTEM_FENCE_MAX_SECONDS


def _delete_fence(row):
    import app
    try:
        app.jobs_table_client.delete_entity(row['PartitionKey'], row['RowKey'], etag=etag(row),
                                           match_condition=MatchConditions.IfNotModified)
    except (ResourceNotFoundError, ResourceModifiedError):
        pass  # Already lifted, or changed under us (a newer fence): leave it.


def _sources_busy(user):
    """Why this library's sources are not idle yet, or '' when they are.

    Settles what an artifact build's capture settles first: a release a
    finished writer could not record, and a reservation whose writer died long
    ago. Any other reservation is a writer between its admission check and its
    release, i.e. possibly mid-write. A live maintenance claim is an index
    build that may still publish."""
    store = configured_store()
    for kind in KINDS:
        row = store.settled(user, kind, store.control(user, kind))
        if row is not None and int(row.get('active') or 0):
            return f'{kind} source writes still in flight'
    try:
        _check_publication_claims(user)
    except SourceBusy as error:
        return str(error)
    return ''


@contextmanager
def self_quiesced(user, *, operation, reason, wait_seconds=None, poll_seconds=None,
                  sleep=time.sleep, clock=time.monotonic):
    """Fence, drain and attest one library for a user-approved wipe, then lift the fence.

    The operator proof (see the module docstring) exists because writers can be
    mid-write where nothing observes them. With the fence up, every tracked
    writer is refused at admission and again just before it writes, and one
    already past that holds a coverage reservation until it finishes. So once
    the fence is up, every kind's ``active`` count is zero and no maintenance
    claim is live -- rechecked under the real catalog lock -- no writer can
    still be mid-write, and this records the proof as ``system:<operation>``.
    Every deployed writer runs this admission code, which is what the operator
    attests by ``legacyWritersStopped``.

    An administrator's fence is never taken over or lifted: proven, it already
    permits the wipe; unproven, the wipe stops with OperatorFenced. A system
    fence left by a wipe whose worker died is adopted, so a retry finishes the
    job and lifts it. Gives up with QuiescenceTimeout after ``wait_seconds``.
    """
    import storage_utils as su
    if not su.DURABLE_INDEX_UPDATES:
        yield
        return
    import app
    operator = SYSTEM_OPERATOR_PREFIX + operation
    existing = _quiescence_row(user)
    if existing is not None and not _is_system_fence(existing):
        if existing.get('proven') is not True:
            raise OperatorFenced('An administrator has paused index updates for this library')
        yield
        return
    if existing is None:
        try:
            app.jobs_table_client.create_entity(dict(
                PartitionKey=QUIESCENCE_PARTITION, RowKey=hashlib.sha256(user.encode()).hexdigest(),
                libraryId=user, fenceId=uuid.uuid4().hex, operator=operator, reason=str(reason),
                proven=False, fencedAt=time.time()))
        except ResourceExistsError:
            pass
        existing = _quiescence_row(user)
        if existing is None or not _is_system_fence(existing):
            raise OperatorFenced('An administrator has paused index updates for this library')
    fence_id = existing['fenceId']
    try:
        if existing.get('proven') is not True:
            from index_artifact_cleanup import artifact_catalog_serialization
            wait = SELF_QUIESCE_WAIT_SECONDS if wait_seconds is None else wait_seconds
            poll = SELF_QUIESCE_POLL_SECONDS if poll_seconds is None else poll_seconds
            deadline = clock() + wait
            while True:
                busy = _sources_busy(user)
                if not busy:
                    with artifact_catalog_serialization(user, storage=su) as guard:
                        busy = _sources_busy(user)
                        if not busy:
                            operator_prove(user, fence_id, guard=guard, operator=operator,
                                reason=f'{reason}: fenced; no source reservation or maintenance claim',
                                all_writers_stopped=True, no_paused_requests=True, legacy_writers_stopped=True)
                            break
                if clock() >= deadline:
                    raise QuiescenceTimeout(f'Library still busy after {wait:.0f}s: {busy}')
                sleep(poll)
        yield
    finally:
        try:
            row = _quiescence_row(user)
            if row is not None and row.get('fenceId') == fence_id:
                _delete_fence(row)
        except Exception:
            # Never mask the wipe's own outcome; check_source_admission lifts it
            # after SYSTEM_FENCE_MAX_SECONDS, and the next wipe adopts it sooner.
            LOG.exception('Could not lift %s fence for library=%r', operator, user)


def partition(user, kind):
    if kind not in KINDS:
        raise ValueError('Unknown automatic artifact kind')
    return 'automatic-' + hashlib.sha256(f'{user}\0{kind}'.encode()).hexdigest()


# How long one reservation change keeps retrying the shared control row before
# giving up. Upload requests wait this long at most; a loss fails the request.
CONTROL_CAS_PATIENCE_SECONDS = float(os.getenv('INDEX_COVERAGE_CAS_PATIENCE_SECONDS', '20'))


def _lost_control_race(error):
    """_change gave up after its CAS retries on the shared control row (an ETag conflict, which Azure
    reports inside a batch as 412)."""
    return isinstance(error, (ResourceModifiedError, ResourceExistsError)) or getattr(error, 'status_code', None) == 412


def _cas(row):
    version = etag(row)
    if not version or version == '*':
        raise RuntimeError('Coverage requires genuine ETags')
    return dict(mode=UpdateMode.REPLACE, etag=version,
                match_condition=MatchConditions.IfNotModified)


@dataclass
class Capture:
    control: object
    dirty: DirtySnapshot

    @property
    def ids(self):
        return [row['sourceId'] for row in self.dirty.rows.values()]


class CoverageStore:
    def __init__(self, table):
        if table is None:
            raise RuntimeError('Automatic index coverage storage unavailable')
        self.table = table

    def control(self, user, kind):
        try:
            return self.table.get_entity(partition(user, kind), CONTROL)
        except ResourceNotFoundError:
            return None

    def ensure(self, user, kind):
        row = self.control(user, kind)
        if row is not None:
            if row.get('coverageVersion') != VERSION:
                raise RuntimeError('Unsupported automatic coverage version')
            return row
        try:
            self.table.create_entity(dict(PartitionKey=partition(user, kind), RowKey=CONTROL,
                libraryId=user, kind=kind, coverageVersion=VERSION, revision=uuid.uuid4().hex,
                active=0, fullRequired=True, base='', coveredRevision=''))
        except ResourceExistsError:
            pass
        return self.control(user, kind)

    def _change(self, user, kind, change, ids=(), deleted=False, extra_ops=()):
        # IDs and the revision advance commit in the SAME partition transaction.
        ids = list(dict.fromkeys(str(value) for value in ids if value))
        limit_page_0 = max(1, 99 - len(extra_ops))
        if ids:
            pages = [ids[:limit_page_0]]
            remaining = ids[limit_page_0:]
            if remaining:
                pages.extend([remaining[i:i + 99] for i in range(0, len(remaining), 99)])
        else:
            pages = [[]]
        result = None
        for page_index, page in enumerate(pages):
            deadline = time.monotonic() + CONTROL_CAS_PATIENCE_SECONDS
            attempt = 0
            while True:
                current = self.ensure(user, kind)
                row = dict(current, revision=uuid.uuid4().hex)
                if page_index == 0:
                    change(row)
                ops = [('update', row, _cas(current))]
                ops.extend(('upsert', dict(PartitionKey=row['PartitionKey'],
                    RowKey='id-' + hashlib.sha256(value.encode()).hexdigest(),
                    sourceId=value, tombstone=bool(deleted), revision=row['revision'])) for value in page)
                if page_index == 0 and extra_ops:
                    ops.extend(extra_ops)
                try:
                    self.table.submit_transaction(ops)
                    result = row
                    break
                except (ResourceModifiedError, ResourceExistsError):
                    if time.monotonic() >= deadline:
                        raise
                except Exception as error:
                    # Azure reports an ETag conflict inside a batch this way.
                    if getattr(error, 'status_code', None) != 412 or time.monotonic() >= deadline:
                        raise
                # Every upload request and Vision write races on this one row
                # per (library, kind). A 16k-file upload kept losing for longer
                # than the old 20 tries (~1.5 s), failing whole init batches
                # with "Upload reservation failed". Full jitter up to 1 s
                # spreads the writers out; give up only after the patience.
                time.sleep(random.uniform(0.001, min(1.0, 0.01 * (2 ** min(attempt, 7)))))
                attempt += 1
        return result

    def begin(self, user, kind, ids, *, uncertain=False, deleted=False,
              reservation_id=None, owner=None, operation=None):
        reservation_id = reservation_id or uuid.uuid4().hex
        res_entity = dict(
            PartitionKey=partition(user, kind),
            RowKey=f'res-{reservation_id}',
            reservationId=reservation_id,
            libraryId=user,
            kind=kind,
            owner=str(owner or os.getenv('CONTAINER_APP_NAME') or os.getenv('HOSTNAME') or 'source_writer'),
            operation=str(operation or 'source_write'),
            startedAt=time.time(),
            idsCount=len(ids),
        )
        def reserve(row):
            row['active'] = int(row.get('active') or 0) + 1
            row['fullRequired'] = bool(row.get('fullRequired') or uncertain)
        # If page 2 fails, the durable active reservation intentionally remains.
        self._change(user, kind, reserve, ids, deleted, extra_ops=[('upsert', res_entity)])
        return reservation_id

    def finish(self, user, kind, reservation_id=None, *, failed=False):
        pk = partition(user, kind)
        if reservation_id is None:
            try:
                raw_rows = self.table.query_entities(f"PartitionKey eq '{pk}' and RowKey ne '{CONTROL}'")
                res_rows = [r for r in raw_rows if str(r.get('RowKey', '')).startswith('res-')
                            and not r.get('reapedAt')]
                if res_rows:
                    reservation_id = res_rows[0].get('reservationId')
            except Exception:
                pass

        extra_ops = []
        if reservation_id:
            res_key = f'res-{reservation_id}'
            try:
                res_row = self.table.get_entity(pk, res_key)
            except ResourceNotFoundError:
                res_row = None
            if res_row is not None:
                # Match on the ETag we read: if the reaper claims the row between
                # this read and the commit, the transaction fails instead of
                # decrementing a count the reaper already released.
                options = dict(etag=etag(res_row), match_condition=MatchConditions.IfNotModified)
                extra_ops = [('delete', dict(PartitionKey=pk, RowKey=res_key), options)]
                if res_row.get('reapedAt'):
                    # The reaper already released this reservation's count; only
                    # drop the marker and bump the revision so in-flight builds
                    # can't certify without this writer's changes.
                    def acknowledge(row):
                        row['fullRequired'] = bool(row.get('fullRequired') or failed)
                    try:
                        self._change(user, kind, acknowledge, extra_ops=extra_ops)
                    except Exception as error:
                        if not (isinstance(error, ResourceNotFoundError) or getattr(error, 'status_code', None) == 404):
                            raise
                    return
            else:
                extra_ops = [('delete', dict(PartitionKey=pk, RowKey=res_key))]

        def complete(row):
            if int(row.get('active') or 0) <= 0:
                raise RuntimeError('Unbalanced source reservation')
            row['active'] -= 1
            row['fullRequired'] = bool(row.get('fullRequired') or failed)

        try:
            self._change(user, kind, complete, extra_ops=extra_ops)
        except Exception as error:
            is_not_found = isinstance(error, ResourceNotFoundError) or getattr(error, 'status_code', None) == 404
            if is_not_found and extra_ops:
                self._change(user, kind, complete)
            elif reservation_id and _lost_control_race(error):
                self._defer_finish(pk, reservation_id, failed)
            else:
                raise

    def _defer_finish(self, pk, reservation_id, failed):
        """The source write committed but every attempt to release its count lost to other writers on the
        shared control row. Raising would fail an upload whose data is saved and leave the reservation open
        until the stale reaper (two hours of index builds waking to find it busy). Instead record on the
        reservation's own row -- no contention there -- that only the release is outstanding; the next
        build releases it (release_finished). If even this write fails, the reaper still covers it."""
        try:
            self.table.upsert_entity(dict(PartitionKey=pk, RowKey=f'res-{reservation_id}',
                                          finishPendingAt=time.time(), finishFailed=bool(failed)), mode=UpdateMode.MERGE)
        except Exception:
            LOG.warning('Could not record pending release of reservation %s', reservation_id, exc_info=True)
            raise
        LOG.warning('Source reservation %s release deferred to the next build after control-row contention', reservation_id)

    def release_finished(self, user, kind):
        """Release reservations whose writer finished but could not release them (see _defer_finish)."""
        released = []
        for res in self.reservations(user, kind):
            if res.get('finishPendingAt'):
                self.finish(user, kind, reservation_id=res['reservationId'], failed=bool(res.get('finishFailed')))
                released.append(res['reservationId'])
        return released

    def reservations(self, user, kind):
        pk = partition(user, kind)
        try:
            raw_rows = self.table.query_entities(
                f"PartitionKey eq '{pk}' and RowKey ne '{CONTROL}'")
            return [dict(r) for r in raw_rows
                    if str(r.get('RowKey', '')).startswith('res-') and not r.get('reapedAt')]
        except Exception:
            return []

    def reap_stale_reservations(self, user, kind, *, max_age=None, now=None):
        """Release reservations whose writer is long gone; the next build is forced full.

        Each reap is one transaction that stamps ``reapedAt`` on the reservation
        row (ETag-guarded) and decrements ``active``. The marker stays so a
        writer that is in fact alive can see its count was already released in
        finish() instead of decrementing again; markers are garbage-collected
        after a grace period.
        """
        max_age = STALE_RESERVATION_SECONDS if max_age is None else max_age
        if max_age <= 0:
            return []
        now = time.time() if now is None else now
        pk = partition(user, kind)

        def reap(row):
            row['active'] = max(0, int(row.get('active') or 0) - 1)
            row.update(fullRequired=True, base='', coveredRevision='')

        reaped = []
        for res in self.reservations(user, kind):
            if now - float(res.get('startedAt') or 0) <= max_age:
                continue
            try:
                current = self.table.get_entity(pk, res['RowKey'])
                if current.get('reapedAt'):
                    continue
                self._change(user, kind, reap, extra_ops=[
                    ('update', dict(current, reapedAt=now), _cas(current))])
            except ResourceModifiedError:
                continue  # the writer finished (or another reaper won) meanwhile
            except Exception as error:
                if isinstance(error, ResourceNotFoundError) or getattr(error, 'status_code', None) == 404:
                    continue
                raise
            reaped.append({key: res.get(key) for key in
                           ('reservationId', 'owner', 'operation', 'startedAt', 'idsCount')})
        if reaped:
            LOG.warning('Reaped stale source reservations for library=%r kind=%s: %s', user, kind, reaped)
        self._collect_reaped_markers(pk, now, max(REAPED_MARKER_GRACE_SECONDS, 4 * max_age))
        return reaped

    def _collect_reaped_markers(self, pk, now, grace):
        try:
            rows = self.table.query_entities(f"PartitionKey eq '{pk}' and RowKey ne '{CONTROL}'")
            for row in rows:
                if (str(row.get('RowKey', '')).startswith('res-') and row.get('reapedAt')
                        and now - float(row['reapedAt']) > grace):
                    self.table.delete_entity(pk, row['RowKey'])
        except Exception:
            LOG.debug('Reaped-marker collection skipped', exc_info=True)

    def settled(self, user, kind, row):
        """`row`, after releasing reservations no writer will ever close: finished ones that could not
        record it, and ones whose writer died long ago. Check this, not the raw row, before waiting
        on `active` -- a waiter that never reaches capture() would otherwise wait forever."""
        if row and int(row.get('active') or 0) and (
                self.release_finished(user, kind) or self.reap_stale_reservations(user, kind)):
            row = self.control(user, kind)
        return row

    def capture(self, user, kind):
        row = self.settled(user, kind, self.ensure(user, kind))
        if row.get('active'):
            raise SourceBusy(f'Active {kind} source intent for {user}')
        pk = row['PartitionKey']
        raw_rows = self.table.query_entities(
            f"PartitionKey eq '{pk}' and RowKey ne '{CONTROL}'")
        dirty = DirtySnapshot((r for r in raw_rows if not str(r.get('RowKey', '')).startswith('res-')), max_rows=LIMIT)
        return Capture(row, dirty)

    def check(self, user, kind, captured):
        current = self.control(user, kind)
        if (current is None or current.get('active') or
                current.get('revision') != captured.control['revision'] or
                etag(current) != etag(captured.control)):
            raise SourceBusy('Source changed during artifact build')

    def certify(self, user, kind, captured, base, *, full):
        import index_publication
        index_publication.check()
        if not base:
            raise RuntimeError('Artifact publication has no durable base')
        if captured.dirty.truncated and not full:
            raise RuntimeError('Truncated captures cannot certify an incremental build')
        self.check(user, kind, captured)
        current = captured.control
        row = dict(current, base=base, coveredRevision=current['revision'],
                   fullRequired=False)
        # Certification is after the actual pointer commit, before any dirty ack.
        try:
            self.table.update_entity(row, **_cas(current))
        except ResourceModifiedError as error:
            raise SourceBusy('Source changed before coverage certification') from error
        index_publication.check()
        if not captured.dirty.truncated:
            acknowledge_dirty(self.table, captured.dirty)
        else:
            # A full scan covers the entire idle revision, including IDs not in
            # the bounded lookahead. Drain in bounded ETag batches. A new writer
            # gets a DIFFERENT revision; never acknowledge its rows.
            while True:
                raw_rows = self.table.query_entities(
                    f"PartitionKey eq '{row['PartitionKey']}' and RowKey ne '{CONTROL}'")
                snapshot = DirtySnapshot((r for r in raw_rows if not str(r.get('RowKey', '')).startswith('res-')), max_rows=LIMIT)
                # Filter against source revision via the control ETag first;
                # if any writer started, leave all remaining rows for next job.
                live = self.control(user, kind)
                if live['revision'] != current['revision'] or live.get('active'):
                    break
                index_publication.check()
                acknowledge_dirty(self.table, snapshot)
                if not snapshot.truncated:
                    break


def configured_store():
    import storage_utils as su
    return CoverageStore(su._CTX.get('search_index_dirty_table_client'))


def wave_pending(user):
    """Guarded waves keep their receipts/aliases; seed coverage after completion."""
    import storage_utils as su
    if not su._CTX.get('wave_owned') or not su._CTX['wave_owned'](user):
        return False
    import app
    from upload_waves import ShadowWaves
    if app.jobs_table_client is None:
        return True
    waves = ShadowWaves(app.jobs_table_client, user)
    control = waves._get('control')
    tail = waves._get(waves.wave_key(control['tailWaveId'])) if control and control.get('tailWaveId') else None
    return bool(tail and tail['state'] not in ('complete', 'cancelled'))


def people_completion(user, ids):
    """Post-FAISS replay hook; pre-write ownership coverage is in SourceTable."""
    import storage_utils as su
    from wave_policy import source_change_active
    if not su.DURABLE_INDEX_UPDATES or not ids:
        return
    if source_change_active() and su._CTX.get('wave_owned') and su._CTX['wave_owned'](user):
        return
    configured_store()._change(user, 'people_embedding', lambda row: None, ids)
    schedule(user, 'people_embedding')


def schedule(user, kind):
    import storage_utils as su
    if kind == 'vector' and not VECTOR_INDEX_AUTOMATIC:
        return  # coverage is still tracked; the artifact is rebuilt on explicit request only
    hook = su.METADATA_INDEX_REQUEST_HOOK
    if hook is None or hook(user, SCOPES.get(kind, kind)) == 'unavailable':
        raise RuntimeError('Automatic artifact scheduling unavailable')


def _is_internal_source_row(source, user, key):
    """Exact reserved identities, never filename/field-based media admission.

    Metadata reserves clustering_maintenance for per-library coordination and
    __system__ for media_delegation_key_YYYYMMDD and ipwork_sweep_lock records.
    Legacy jobs and performance partitions hold job status and throughput
    records (still read by app fallback paths). All four whole partitions are
    internal. No library-partition sentinel is
    reserved here: __init__ belongs to the separate trash index table. Preserve
    media reservations, processing rows, tombstones and odd/extensionless names,
    even when finalization fields are absent. Hash control identities are shared
    with their schema. Apply this before old reads AND source admission checks.
    """
    if source == 'metadata':
        return user in {'clustering_maintenance', '__system__', 'jobs', 'performance'}
    if source == 'hash':
        from upload_hash_snapshot import CONTROL_ROWS
        return key in CONTROL_ROWS
    return False


_KEY_ONLY_SOURCES = frozenset({'embeddings', 'hash', 'person', 'face_embeddings'})


class _CachedRow(dict):
    """A metadata row as this scope last saw it, with the ETag of that version."""
    def __init__(self, row, etag_value):
        super().__init__(row)
        self.metadata = {'etag': etag_value}


def _cache_key(args, kwargs):
    if kwargs.get('select') is not None:
        return None
    user = kwargs.get('partition_key', args[0] if args else None)
    key = kwargs.get('row_key', args[1] if len(args) > 1 else None)
    return (user, key) if isinstance(user, str) and isinstance(key, str) else None


def _remember_read(scope, args, kwargs, row):
    key = _cache_key(args, kwargs)
    version = etag(row)
    if key is not None and version:
        scope.rows[key] = _CachedRow(row, version)


def _remember_write(scope, name, entity, options, old, response):
    """Keep the row this write produced, so the next conditional write on it need not read it again.

    Only a merge onto a row already cached, or a replace, yields a row known in full; anything else forgets it."""
    key = (str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or ''))
    version = response.get('etag') if isinstance(response, dict) else None
    if name not in ('update_entity', 'upsert_entity') or not version or version == '*':
        return
    mode = options.get('mode')
    if mode == UpdateMode.REPLACE:
        scope.rows[key] = _CachedRow(entity, version)
    elif old is not None:
        scope.rows[key] = _CachedRow({**old, **entity}, version)


_HELD_ROWS = ContextVar('automatic_held_rows', default=None)


@contextmanager
def held_rows(source, rows):
    """Rows the caller has just read from ``source``, so the write is not preceded by a second read of each.

    ``rows`` are (user, key, row as read, before any change). A metadata row is used only for a write
    conditional on that row's own ETag, the same rule as the coalesced scope's cache. A face row is used for
    any update: an unconditional face write is already recorded as uncertain coverage."""
    held = {}
    for user, key, row in rows:
        held[source, user, key] = _CachedRow(row, etag(row))
    token = _HELD_ROWS.set(held)
    try:
        yield
    finally:
        _HELD_ROWS.reset(token)


def held_metadata_rows(rows):
    return held_rows('metadata', rows)


def _cached_old(source, user, key, operation, entity, options):
    """The row a conditional update is written against, when this scope already holds that very version.

    The write only succeeds if the stored row still carries that ETag, so a row that changed since is
    rejected by the write itself; the field diff below is never applied to a different version."""
    scope, held = _COALESCED.get(), _HELD_ROWS.get()
    if source == 'face' and operation in ('update', 'delete'):
        return (held or {}).get((source, user, key))
    if (scope is None and held is None) or source != 'metadata' or operation != 'update':
        return None
    if options.get('match_condition') != MatchConditions.IfNotModified:
        return None
    cached = (held or {}).get((source, user, key))
    if cached is None and scope is not None:
        cached = scope.rows.get((user, key))
    if cached is None or (options.get('etag') or etag(entity)) != etag(cached):
        return None
    return cached


_OLD_ROW_READ_WORKERS = 16


def _prefetch_old_rows(source, table, operations):
    """The previous rows of a transaction's operations, read together: {(user, key): row, None or the error}.

    One read at a time made a 100-row transaction wait for 100 round trips before it was sent."""
    if source in _KEY_ONLY_SOURCES:
        return {}
    keys = []
    for operation in operations:
        op, entity = operation[:2]
        user, key = str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or '')
        if (user and key and not _is_internal_source_row(source, user, key)
                and _cached_old(source, user, key, op, entity, operation[2] if len(operation) > 2 else {}) is None):
            keys.append((user, key))
    keys = list(dict.fromkeys(keys))
    if len(keys) < 2:
        return {}

    def read(pair):
        try:
            return table.get_entity(*pair)
        except ResourceNotFoundError:
            return None
        except Exception as error:
            return error

    with ThreadPoolExecutor(max_workers=min(_OLD_ROW_READ_WORKERS, len(keys))) as executor:
        return dict(zip(keys, executor.map(read, keys)))


def mutation_targets(source, table, operation, entity, options, prefetched=None):
    """Exclude exact internal rows, then derive old AND new owners before writes."""
    import storage_utils as su
    user, key = str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or '')
    if not user or not key:
        raise ValueError('Source mutation requires partition and row identity')
    if _is_internal_source_row(source, user, key):
        return user, {}, False, operation == 'delete'
    old, uncertain = _cached_old(source, user, key, operation, entity, options), False
    try:
        # These sources map a write to a fixed kind and the exact row key, and
        # face_embeddings classifies by the photofaces row, so the row's own
        # previous value is never consulted: skip a read per tracked write.
        if old is None and source not in _KEY_ONLY_SOURCES:
            if prefetched is not None and (user, key) in prefetched:
                old = prefetched[user, key]
                if isinstance(old, Exception):
                    old, uncertain = None, True
            else:
                old = table.get_entity(user, key)
    except ResourceNotFoundError:
        pass
    except Exception:
        uncertain = True
    deleted = operation == 'delete'
    conditional = bool(old is not None and operation in ('update', 'delete') and
        options.get('match_condition') == MatchConditions.IfNotModified and
        (options.get('etag') or etag(entity)) == etag(old))
    if source == 'metadata':
        # A field diff is safe only against the very same source ETag. Partial
        # unconditional merges use ALL supplied fields, not a racy prior read.
        fields = {k for k in entity if k not in {'PartitionKey', 'RowKey'} and
                  (not conditional or entity.get(k) != old.get(k))}
        if operation == 'update' and options.get('mode') == UpdateMode.REPLACE:
            fields.update(set(old or {}) - set(entity))
        if operation == 'upsert' and options.get('mode') == UpdateMode.REPLACE:
            # Replacement may remove fields from a concurrently changed row;
            # a pre-read without source CAS cannot enumerate that difference.
            uncertain = True
        fields = {k for k in fields if not k.startswith(('indexPending', 'processingCompletion',
                   'processingLease', 'processingReceipt')) and k not in {'last_processing_update'}}
        kinds = set(su.metadata_index_kinds(fields)).intersection({'vector', 'tag_embedding'})
        if fields - {'photoEmbedding', 'semanticEmbedding'}:
            kinds.add('lexical_artifact')
        if deleted or uncertain:
            kinds.update(('vector', 'tag_embedding', 'lexical_artifact'))
        return user, {kind: [key] for kind in kinds}, uncertain, deleted
    if source == 'embeddings':
        return user, {'vector': [key]}, uncertain, deleted
    if source == 'hash':
        return user, {'hash': [key]}, uncertain, deleted
    if source == 'person':
        return user, {'people_embedding': [key]}, uncertain, deleted
    if source in ('face', 'face_embeddings'):
        face = old
        if source == 'face_embeddings':
            try:
                face = (_HELD_ROWS.get() or {}).get(('face', user, key))
                if face is None:
                    face = su._CTX['face_table_client'].get_entity(user, key)
            except ResourceNotFoundError:
                face = None
            except Exception:
                uncertain = True
        owners = {str((face or {}).get('personId') or '')}
        if source == 'face' and not deleted:
            owners.add(str(entity.get('personId') or ''))
        owners.discard('')
        # Unconditional face replacement/delete can race an owner change;
        # tracking the observed owners alone is not complete coverage.
        if source == 'face' and old is not None and not conditional:
            uncertain = True
        return user, {'people_embedding': sorted(owners)} if owners or uncertain else {}, uncertain, deleted
    raise ValueError('Unknown source table')


class _WaveAssignmentCoverage:
    """One conservative people-embedding reservation for a bounded wave page.

    Only the exact face/person proxies supplied by the journaled caller can
    share it. Live source reads/CAS stay with that caller; uncertain=True covers
    ALL old/new owners, including owners discovered during foreground races.
    Admission is still read before every source effect. Never inherit this
    mutable scope into a different thread or quiesced cleanup operation.
    """
    def __init__(self, user, face_table, person_table, check, max_faces):
        self.user, self.check = user, check
        self.clients = ((face_table, 'face'), (person_table, 'person'))
        self.thread = threading.get_ident()
        self.limit, self.writes = max_faces * 2, 0
        self.wave_owned = None
        self.store = self.reservation = None
        self.admitted_at = None

    def _admit(self, *, fresh=False):
        """Read the fence, or reuse a read from the last WAVE_COVERAGE_ADMISSION_CACHE_SECONDS.

        Each face is two or three source writes and the fence row is almost always
        absent (a 404 read, ~8 ms). A fence still stops this page within the window;
        a library clean waits for the page's own reservation either way. fresh=True
        always reads (after begin, where the fence may have changed)."""
        ttl = float(os.getenv('WAVE_COVERAGE_ADMISSION_CACHE_SECONDS', '2'))
        if not fresh and self.admitted_at is not None and time.monotonic() - self.admitted_at < ttl:
            return
        check_source_admission(self.user)
        self.admitted_at = time.monotonic()

    def write(self, proxy, name, method, args, options):
        from wave_policy import source_change_active
        if (threading.get_ident() != self.thread or not source_change_active()
                or not any(proxy is client and proxy.source == source for client, source in self.clients)
                or current_cleanup_check(self.user) is not None):
            return _UNHANDLED
        if name == 'submit_transaction':
            # A page-batched apply: the same operations as above, grouped by table and partition.
            operations = args[0] if args else options.get('entity_operations')
            if not self._transaction_covered(proxy, operations):
                return _UNHANDLED
            count = len(operations)
        else:
            if name not in ('create_entity', 'update_entity'):
                return _UNHANDLED
            row = args[0] if args else options.get('entity')
            if not self._covered(proxy, name, row, options):
                return _UNHANDLED
            count = 1
        if self.wave_owned is None:
            import storage_utils as su
            self.wave_owned = bool(su._CTX.get('wave_owned') and su._CTX['wave_owned'](self.user))
        if not self.wave_owned:
            return _UNHANDLED
        if self.writes + count > self.limit:
            raise RuntimeError('Wave assignment coverage page exceeded its write bound')
        self.check()
        self._admit()
        if self.reservation is None:
            self.store = configured_store()
            # Assign only after confirmed begin. An ambiguous begin must remain
            # active/fail-closed, just as in the ordinary per-write protocol.
            from processing_diagnostics import wave_phase_scope
            with wave_phase_scope('coverage_begin'):
                self.reservation = self.store.begin(self.user, 'people_embedding', [],
                    uncertain=True, operation='wave_assignment_page')
            from processing_metrics import add
            add(cluster_coverage_pages=1)
            self._admit(fresh=True)  # Fence may have changed during begin.
        self.check()
        self.writes += count
        from processing_metrics import add
        add(cluster_coverage_writes=count)
        return method(*args, **options)

    def _covered(self, proxy, name, row, options):
        if not isinstance(row, dict) or row.get('PartitionKey') != self.user or not row.get('RowKey'):
            return False
        # The live wave adapter only creates people, and all updates carry the
        # genuine observation ETag. Other source operations keep normal tracking.
        if name == 'create_entity':
            return proxy.source == 'person'
        return bool(options.get('etag')) and options['etag'] != '*' \
            and options.get('match_condition') == MatchConditions.IfNotModified

    def _transaction_covered(self, proxy, operations):
        """Only transactions made solely of operations the single-write rules accept: person creates and
        genuine-ETag updates, all in this library's partition. Anything else keeps normal tracking."""
        if not isinstance(operations, (list, tuple)) or not operations:
            return False
        for operation in operations:
            if not isinstance(operation, (list, tuple)) or len(operation) < 2:
                return False
            kind, row = operation[0], operation[1]
            options = operation[2] if len(operation) > 2 and isinstance(operation[2], dict) else {}
            if kind not in ('create', 'update'):
                return False
            if not self._covered(proxy, kind + '_entity', row, options):
                return False
        return True


@contextmanager
def wave_assignment_coverage(user, face_table, person_table, check, *, max_faces=128):
    """Lazy, thread-local coverage; close before progress/snapshot publication."""
    import storage_utils as su
    if type(max_faces) is not int or not 1 <= max_faces <= 128:
        raise ValueError('Wave coverage page must contain between 1 and 128 faces')
    if (not su.DURABLE_INDEX_UPDATES
            or os.getenv('WAVE_CLUSTER_COVERAGE_BATCH_ENABLED', 'true').lower() not in ('true', '1', 'yes')):
        yield
        return
    if _WAVE_ASSIGNMENT_COVERAGE.get() is not None:
        raise RuntimeError('Nested wave assignment coverage pages are not supported')
    scope = _WaveAssignmentCoverage(user, face_table, person_table, check, max_faces)
    token = _WAVE_ASSIGNMENT_COVERAGE.set(scope)
    source_error = None
    try:
        yield
    except BaseException as error:
        source_error = error
        raise
    finally:
        _WAVE_ASSIGNMENT_COVERAGE.reset(token)
        if scope.reservation is not None:
            try:
                from processing_diagnostics import wave_phase_scope
                with wave_phase_scope('coverage_finish'):
                    scope.store.finish(user, 'people_embedding', reservation_id=scope.reservation,
                                       failed=source_error is not None)
            except BaseException as error:
                from processing_metrics import add
                add(cluster_coverage_finish_errors=1)
                error.add_note(f'Wave assignment source finish failed: library={user!r}')
                finalization = BaseExceptionGroup('Automatic source finalization failed; retry required', [error])
                if source_error is not None:
                    raise source_error from finalization
                raise finalization


_COALESCED = ContextVar('automatic_coalesced_reservations', default=None)


# A process-wide mark is joined by every overlapping coalesced scope instead
# of each request opening its own: during a 16k-file upload dozens of
# requests raced on the same control rows (31% of transactions lost), and the
# losers failed whole upload batches. Rotate well inside the stale reaper's
# window so a continuously busy process never holds a mark the reaper claims.
SHARED_RESERVATION_MAX_SECONDS = float(os.getenv('INDEX_SHARED_RESERVATION_MAX_SECONDS', '300'))
_SHARED_LOCK = threading.Lock()
_SHARED = {}


class _SharedMark:
    def __init__(self):
        self.lock = threading.Lock()
        self.reservation = None
        self.started = 0.0
        self.holders = 0
        self.failed = False
        self.uncertain = True


def _join_shared(store, user, kind, *, deleted, operation, uncertain=True):
    key = (id(store.table), user, kind)
    with _SHARED_LOCK:
        mark = _SHARED.get(key)
        if mark is None or (mark.reservation is not None
                            and time.monotonic() - mark.started > SHARED_RESERVATION_MAX_SECONDS):
            mark = _SharedMark()
            _SHARED[key] = mark
        # Counted before begin, so the mark cannot be finished under a joiner.
        mark.holders += 1
    try:
        with mark.lock:
            if mark.reservation is None:
                mark.reservation = store.begin(
                    user, kind, [], uncertain=uncertain, deleted=deleted,
                    owner=os.getenv('CONTAINER_APP_NAME') or os.getenv('HOSTNAME') or 'source_writer',
                    operation=operation)
                mark.uncertain = bool(uncertain)
                mark.started = time.monotonic()
            elif uncertain and not mark.uncertain:
                # The mark began with exact IDs; this write has none to give.
                store._change(user, kind, lambda row: row.update(fullRequired=True))
                mark.uncertain = True
    except BaseException:
        _leave_shared(store, user, kind, key, mark, failed=True)
        raise
    return key, mark


def _leave_shared(store, user, kind, key, mark, *, failed):
    with _SHARED_LOCK:
        mark.holders -= 1
        mark.failed = mark.failed or failed
        last = mark.holders == 0
        if last and _SHARED.get(key) is mark:
            del _SHARED[key]
    if last and mark.reservation is not None:
        store.finish(user, kind, reservation_id=mark.reservation, failed=mark.failed)


class _CoalescedReservations:
    """One durable reservation per (library, kind) for a whole wave source.

    Wave-owned writes drop their IDs and always mark the kind fullRequired, so
    the per-write reservation carries no information a single open reservation
    does not. The reservation is persisted before the first write and stays
    active until the scope exits; a SIGKILL leaves it orphaned and fail-closed,
    exactly as a mid-write crash does today. Overlapping scopes in this process
    share it (see _join_shared); the last one to exit finishes it.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.held = {}
        self.failed = set()
        # Fence checks already passed while this scope held a reservation for
        # the library (see scope_checked).
        self.checked = set()
        # Metadata rows this scope read or wrote, by (user, key); see _CachedRow.
        self.rows = {}
        # Exact IDs for kinds whose wave writes stay incremental-safe; flushed
        # into the control partition before the reservation finishes.
        self.ids = {}

    def reserve(self, user, kind, *, deleted, operation, ids=None):
        # ids is None: the write is uncertain (IDs dropped, fullRequired).
        with self.lock:
            if ids is not None:
                self.ids.setdefault((user, kind), set()).update(ids)
            held = self.held.get((user, kind))
            if held is not None:
                if ids is None and not held[1].uncertain:
                    configured_store()._change(user, kind, lambda row: row.update(fullRequired=True))
                    held[1].uncertain = True
                return
            self.held[(user, kind)] = _join_shared(configured_store(), user, kind,
                                                   deleted=deleted, operation=operation,
                                                   uncertain=ids is None)

    def flush_ids(self, store, user, kind):
        ids = sorted(self.ids.pop((user, kind), ()))
        if not ids:
            return
        if len(ids) > KIND_ID_CAPS.get(kind, 512):
            store._change(user, kind, lambda row: row.update(fullRequired=True))
        else:
            store._change(user, kind, lambda row: None, ids)

    def fail(self, keys):
        with self.lock:
            self.failed.update(keys)

    def reserving(self, user):
        return any(held_user == user for held_user, _ in self.held)


def scope_checked(user, check):
    """Whether ``check`` already passed for ``user`` in this coalesced scope.

    Library cleanup proves quiescence only once no source reservation is
    active (_sources_busy), and this scope's durable reservation stays active
    until the scope exits. A fence check that passed while it was held
    therefore still holds for every later write in the scope: a clean that
    fences afterwards waits for this scope to finish before it can wipe. Before
    the scope holds a reservation for the library, every call checks again.
    """
    scope = _COALESCED.get()
    if scope is None:
        return False
    with scope.lock:
        return scope.reserving(user) and (user, check) in scope.checked


def record_scope_check(user, check):
    """Remember a passed fence check; ignored unless a reservation is held."""
    scope = _COALESCED.get()
    if scope is None:
        return
    with scope.lock:
        if scope.reserving(user):
            scope.checked.add((user, check))


@contextmanager
def coalesced_source_reservations():
    """Share wave-owned source reservations across all writes in this scope.

    Re-entrant: an inner scope joins the outer one. Writes made in threads that
    do not inherit this context fall back to per-write reservations.
    """
    if _COALESCED.get() is not None:
        yield
        return
    scope = _CoalescedReservations()
    token = _COALESCED.set(scope)
    body_error = None
    try:
        yield
    except BaseException as error:
        body_error = error
        raise
    finally:
        _COALESCED.reset(token)
        failures = []
        if scope.held:
            store = configured_store()
            for (user, kind), (key, mark) in list(scope.held.items()):
                try:
                    if body_error is None and (user, kind) not in scope.failed:
                        scope.flush_ids(store, user, kind)
                    _leave_shared(store, user, kind, key, mark,
                                  failed=body_error is not None or (user, kind) in scope.failed)
                except BaseException as error:
                    error.add_note(f'Coalesced source finish failed: library={user!r}, kind={kind}, reservation={mark.reservation}')
                    failures.append(error)
        if failures:
            finalization = BaseExceptionGroup('Coalesced source finalization failed; retry required', failures)
            if body_error is not None:
                raise body_error from finalization
            raise finalization


# Transactions of one bulk write sent side by side. 1 sends them one at a time.
SOURCE_BATCH_WORKERS = max(1, int(os.getenv('DELETE_SOURCE_WRITE_CONCURRENCY', '4')))


class _BatchFailure(Exception):
    pass


class SourceTable:
    """Reserve before source writes; finalize every successfully begun intent.

    Finish ALL reservations before attempting ALL post-write schedules, even
    when either pass fails. Report failures as an exception group (chained under
    the original source/begin error when present), so successful source writes
    with failed finalization remain caller-visible/retryable. A failed begin is
    NOT balanced: partial/unknown commits intentionally leave active fail-closed.
    Exact internal identities bypass tracking; media admission does not depend
    on filename extensions, processing state or finalization fields.
    """
    MUTATIONS = {'create_entity', 'update_entity', 'upsert_entity', 'delete_entity', 'submit_transaction'}

    def __init__(self, table, source):
        self.table, self.source = table, source

    def __getattr__(self, name):
        method = getattr(self.table, name)
        source = self.source
        if name == 'get_entity' and source == 'metadata':
            @wraps(method)
            def read(*args, **kwargs):
                row = method(*args, **kwargs)
                scope = _COALESCED.get()
                if scope is not None:
                    _remember_read(scope, args, kwargs, row)
                return row
            return read
        if name not in self.MUTATIONS:
            return method
        if source == 'metadata':
            raw = method

            @wraps(raw)
            def method(*args, **kwargs):  # noqa: F811 - the table method, keeping the scope's row cache current
                scope = _COALESCED.get()
                entity = args[0] if args else kwargs.get('entity')
                if scope is None or name == 'submit_transaction' or not isinstance(entity, dict):
                    if scope is not None:
                        scope.rows.clear()
                    return raw(*args, **kwargs)
                key = (str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or ''))
                old = scope.rows.pop(key, None)
                response = raw(*args, **kwargs)
                _remember_write(scope, name, entity, {'mode': kwargs.get('mode', args[1] if len(args) > 1 else None)},
                                old, response)
                return response

        return self._tracked(name, method)

    def submit_transactions(self, batches, *, workers=None):
        """Send several independent transactions side by side under one reservation per (library, kind).

        The batches must not share rows. Every source ID is registered before the first batch is sent, and
        the reservation is finished once all have ended (as failed if any failed). Returns one entry per
        batch, in order: None when it committed, otherwise the error. Nothing is raised for a failed write,
        so the caller retries just the failed batches.
        """
        batches = [list(batch) for batch in batches]
        results = [None] * len(batches)
        workers = SOURCE_BATCH_WORKERS if workers is None else workers
        # A wave assignment page counts and checks each write on its own thread.
        if len(batches) < 2 or workers < 2 or _WAVE_ASSIGNMENT_COVERAGE.get() is not None:
            for index, batch in enumerate(batches):
                try:
                    self.submit_transaction(batch)
                except Exception as error:
                    results[index] = error
            return results
        send = self.table.submit_transaction

        def run(_operations):
            scope = _COALESCED.get()
            if scope is not None and self.source == 'metadata':
                scope.rows.clear()

            def one(index):
                try:
                    send(batches[index])
                except Exception as error:
                    results[index] = error

            with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as executor:
                list(executor.map(one, range(len(batches))))
            if any(error is not None for error in results):
                raise _BatchFailure()

        try:
            self._tracked('submit_transaction', run)([operation for batch in batches for operation in batch])
        except _BatchFailure as failure:
            # A cause means the reservation could not be finished either: no batch counts as done.
            if failure.__cause__ is not None:
                return [failure.__cause__] * len(batches)
        except Exception as error:
            return [error] * len(batches)
        return results

    def _tracked(self, name, method):
        @wraps(method)
        def write(*args, **kwargs):
            import storage_utils as su
            if self.source == 'metadata':
                recent_writes.note_call(name, args, kwargs)
            if not su.DURABLE_INDEX_UPDATES:
                return method(*args, **kwargs)
            scope = _WAVE_ASSIGNMENT_COVERAGE.get()
            if scope is not None:
                result = scope.write(self, name, method, args, kwargs)
                if result is not _UNHANDLED:
                    return result
            if name == 'submit_transaction':
                operations = list(args[0] if args else kwargs['entity_operations'])
                if args:
                    args = (operations,) + args[1:]
                else:
                    kwargs['entity_operations'] = operations
            elif name == 'delete_entity':
                entity = kwargs.get('entity')
                if entity is None and args and isinstance(args[0], dict):
                    entity = args[0]
                if entity is None:
                    entity = dict(PartitionKey=kwargs.get('partition_key', args[0] if args else ''),
                                  RowKey=kwargs.get('row_key', args[1] if len(args) > 1 else ''))
                operations = [('delete', entity, kwargs)]
            else:
                entity = args[0] if args else kwargs['entity']
                operations = [(name.split('_')[0], entity, kwargs)]
            targets, uncertain, deleted = {}, {}, {}
            from wave_policy import source_change_active
            # Ownership is one durable policy read per library; resolve it (and
            # the admission fence) once per library for this write, not once per
            # operation/kind.
            wave_by_user, admitted = {}, set()

            def wave_owned(user):
                if user not in wave_by_user:
                    wave_by_user[user] = bool(source_change_active() and su._CTX.get('wave_owned')
                                              and su._CTX['wave_owned'](user))
                return wave_by_user[user]

            prefetched = _prefetch_old_rows(self.source, self.table, operations)
            for operation in operations:
                op, entity = operation[:2]
                options = operation[2] if len(operation) > 2 else {}
                user = str(entity.get('PartitionKey') or '')
                key = str(entity.get('RowKey') or '')
                if user and key and _is_internal_source_row(self.source, user, key):
                    continue
                cleanup_check = current_cleanup_check(user)
                if cleanup_check is not None:
                    cleanup_check()
                elif user not in admitted:
                    if not scope_checked(user, 'admission'):
                        check_source_admission(user)
                    admitted.add(user)
                user, kinds, unsafe, gone = mutation_targets(self.source, self.table, op, entity, options, prefetched)
                wave = wave_owned(user)
                for kind, ids in kinds.items():
                    pair = (user, kind)
                    # A wave writes only its declared members, so under
                    # incremental publish their lexical IDs are exact.
                    exact = (wave and kind == 'lexical_artifact' and not unsafe and not gone
                             and su.WAVE_INCREMENTAL_PUBLISH)
                    targets.setdefault(pair, set()).update(() if wave and not exact else ids)
                    uncertain[pair] = uncertain.get(pair, False) or unsafe or (wave and not exact)
                    deleted[pair] = deleted.get(pair, False) or gone
            if not targets:
                return method(*args, **kwargs)
            cleanup = _QUIESCED_CLEANUP.get()
            if cleanup is not None:
                if any(user != cleanup[0] for user, kind in targets):
                    raise RuntimeError('Cross-library quiesced source cleanup')
                cleanup[1]()
                result = method(*args, **kwargs)
                cleanup[1]()
                return result
            store = configured_store()
            coalesced, coalesced_keys = _COALESCED.get(), []
            reserved = []
            success = False
            source_error = None
            try:
                for (user, kind), ids in sorted(targets.items()):
                    # The admission fence was checked per library above; the
                    # final fence check below still precedes the source write.
                    # WorkStore persistence precedes source storage; a queue
                    # failure cannot erase evidence, even if source write fails.
                    if not wave_owned(user):
                        schedule(user, kind)
                    elif coalesced is not None:
                        coalesced.reserve(user, kind, deleted=deleted[user, kind],
                                          operation=f'{self.source}.{name}',
                                          ids=None if uncertain[user, kind] else targets[user, kind])
                        coalesced_keys.append((user, kind))
                        continue
                    res_id = store.begin(user, kind, ids, uncertain=uncertain[user, kind],
                                         deleted=deleted[user, kind],
                                         owner=os.getenv('CONTAINER_APP_NAME') or os.getenv('HOSTNAME') or 'source_writer',
                                         operation=f'{self.source}.{name}')
                    reserved.append((user, kind, res_id))
                for user in dict.fromkeys(user for user, _ in sorted(targets)):
                    if scope_checked(user, 'admission'):
                        continue
                    check_source_admission(user)
                    record_scope_check(user, 'admission')
                result = method(*args, **kwargs)
                success = True
                return result
            except BaseException as error:
                source_error = error
                raise
            finally:
                if coalesced_keys and not success:
                    coalesced.fail(coalesced_keys)
                failures = []
                for user, kind, res_id in reserved:
                    try:
                        store.finish(user, kind, reservation_id=res_id, failed=not success)
                    except BaseException as error:
                        error.add_note(f'Automatic source finish failed: library={user!r}, kind={kind}, reservation={res_id}')
                        failures.append(error)
                for user, kind, _ in reserved:
                    try:
                        if not wave_owned(user):
                            # A very fast worker may consume the pre-write wakeup
                            # before begin(). Advance again AFTER the source commit.
                            schedule(user, kind)
                    except BaseException as error:
                        error.add_note(f'Automatic source schedule failed: library={user!r}, kind={kind}')
                        failures.append(error)
                if failures:
                    finalization = BaseExceptionGroup('Automatic source finalization failed; retry required', failures)
                    if source_error is not None:
                        # Preserve type, identity and traceback of the original
                        # source failure while exposing EVERY finalization error.
                        raise source_error from finalization
                    raise finalization
        return write


def artifact_base(user, kind):
    import storage_utils as su
    if kind == 'hash':
        import upload_hash_snapshot as hashes
        return str(hashes._row(su._CTX['hash_index_table_client'], user, hashes.SNAPSHOT_ROW).get('blobName') or '')
    loader = getattr(su, '_load_' + ('lexical' if kind == 'lexical_artifact' else kind) + '_index_manifest')
    manifest = loader(user)
    if kind == 'lexical_artifact':
        from lexical_incremental import effective_snapshot_version
        return effective_snapshot_version(manifest)
    return str(manifest.get('baseSourceVersion') if manifest.get('dirty') else manifest.get('sourceVersion') or '')


@serialize_catalog
def run(user, kind, *, people_model):
    """Runtime policy: strict targeted API when certified, otherwise full seed."""
    import storage_utils as su
    import vision_utils
    check_source_admission(user)
    if wave_pending(user):
        raise SourceBusy('Guarded wave must finish before automatic artifact seed')
    store = configured_store()
    captured = store.capture(user, kind)
    previous = artifact_base(user, kind)
    control = captured.control
    full = bool(control.get('fullRequired') or not previous or previous != control.get('base')
                or captured.dirty.truncated or len(captured.ids) > KIND_ID_CAPS.get(kind, 512))
    if not full and not captured.ids and control.get('coveredRevision') == control['revision']:
        return {'status': 'noop'}
    check = lambda: store.check(user, kind, captured)
    check()
    if kind == 'hash':
        import upload_hash_snapshot as hashes
        epoch = hashes._epoch(su._CTX['hash_index_table_client'], user)
        if full:
            receipt = hashes.rebuild_snapshot(user, publication_check=check)
        else:
            receipt = hashes.upgrade_snapshot(user, captured.ids, expected_blob_name=previous,
                complete_dirty_hashes=True, expected_delete_epoch=epoch, publication_check=check,
                strict_source_reads=True)
    else:
        refresh = getattr(su, 'refresh_user_' + ('lexical' if kind == 'lexical_artifact' else kind) + '_index')
        options = {}
        if kind == 'tag_embedding':
            options['model_version'] = vision_utils.get_text_embedding_version()
            if full:
                options['bootstrap_incremental'] = True
        if kind == 'people_embedding':
            if not people_model:
                raise RuntimeError('Configured representative embedding identity required')
            options['model_version'] = people_model
        if not full:
            options.update(previous_source_version=previous, incremental_only=True)
            options['affected_person_ids' if kind == 'people_embedding' else 'affected_filenames'] = captured.ids
        elif kind in ('vector', 'lexical_artifact'):
            options['force_full'] = True
        receipt = refresh(user, **options)
        # Strict APIs return None on incompatibility OR IO/publication failure.
        # Do NOT hide a failed commit behind a second build in the same attempt.
        # Persist full fallback for the next durable retry instead.
        if receipt is None:
            store._change(user, kind, lambda row: row.update(fullRequired=True))
            raise RuntimeError('Artifact deferred; retained dirty IDs for full retry')
    if receipt is None:
        raise RuntimeError('Artifact did not publish')
    check()
    base = artifact_base(user, kind)
    store.certify(user, kind, captured, base, full=full)
    result = {'status': 'full' if full else 'incremental', 'kind': kind, 'sourceVersion': base,
              'dirtyCount': len(captured.ids), 'truncated': captured.dirty.truncated}
    if isinstance(receipt, dict):
        result['rowCount'] = receipt.get('rows', 0)
    elif hasattr(receipt, 'row_count'):
        result['rowCount'] = receipt.row_count
    elif hasattr(receipt, 'row_keys'):
        result['rowCount'] = len(receipt.row_keys)
    elif hasattr(receipt, 'person_ids'):
        result['rowCount'] = len(receipt.person_ids)
    return result
