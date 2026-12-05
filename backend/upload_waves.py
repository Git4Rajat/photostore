"""Transactional shadow intake/barrier protocol. No queue or worker dependencies.

Rows share one library partition in the existing jobs table, outside job-status
partitions. Every membership/evidence mutation fences the control row. A paged
scan may publish shadow readiness only against its original control revision.
This observational protocol MUST NOT be used as a production stage release.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import random
import time
import uuid
from itertools import islice

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableTransactionError, UpdateMode

MAX_PAGE = 20
# Registration creates one entity per item plus shared session, wave, control,
# policy and execution-guard operations. Keep enough headroom below Azure
# Table's 100-operation transaction limit while avoiding five tiny commits for
# every 100 manifest items. Other wave paths retain MAX_PAGE because their
# per-item transaction fan-out is larger.
REGISTER_MAX_PAGE = 90
MAX_RETRIES = 16
# resolve_many refreshes its item/member reads on every Nth attempt (see there).
REFRESH_EVERY = 3
# How long a wave mutation keeps retrying the shared library control row once
# MAX_RETRIES attempts have lost. Every finalize in a large upload resolves its
# items through that one row; at ~350 files/min a quarter of finalize-batch
# requests lost 16 races in a row (~1-2 s) and failed with 503 even though
# the photos themselves were stored. Same patience as index coverage (#209).
MUTATION_PATIENCE_SECONDS = float(os.getenv('UPLOAD_WAVE_MUTATION_PATIENCE_SECONDS', '20'))
# Longest pause between lost races. One attempt (re-read, commit) takes about
# 0.1-0.2 s, so a pause of up to 0.5 s let a request sit out several commits by
# its neighbours; at ~100 ms the slowest requests finish roughly twice as fast
# in a four-writer simulation, with the same number of races lost overall.
RETRY_PAUSE_CAP_SECONDS = 0.1


def coalescing():
    """(hold seconds, max members, max seconds) bounding how long a closed wave stays joinable.

    Every wave pays an O(library) setup in cluster and index, so a selection chain (the browser's
    900-file chunks, back-to-back selections) that closes and reopens within the hold joins the same
    wave instead of starting a successor per chunk. A hold of 0 restores one wave per closed intake."""
    def number(name, default):
        try:value=float(os.getenv(name,default))
        except ValueError:return float(default)
        return value if value>=0 else float(default)
    return (number('WAVE_COALESCE_HOLD_SECONDS',90), int(number('WAVE_COALESCE_MAX_FILES',4000)),
            number('WAVE_COALESCE_MAX_SECONDS',900))


def _joinable(wave, now, limits):
    """Whether a closed, coalescing wave still takes a new session: Vision has not claimed it and its caps hold."""
    hold, max_files, max_seconds = limits
    if not wave.get('coalesced') or wave['state'] not in ('collecting', 'waiting_predecessor', 'processing_pending'):
        return False
    if wave['openSessions']:
        return True  # overlapping selections always share the wave they are already feeding
    return (hold > 0 and wave['memberCount'] < max_files
            and now - wave.get('firstClosedAt', now) < max_seconds)
EMPTY_DIGEST = hashlib.sha256(b'upload-wave-shadow-v1').hexdigest()


class Conflict(RuntimeError):
    pass


class IntakeBindingConflict(Conflict):
    """A durable result differs; replaying the same request cannot repair it."""
    def __init__(self, fields):
        self.fields = sorted(fields)
        super().__init__('Resolved intake item cannot be rebound: ' + ', '.join(self.fields))


class ArtifactCleanupBusy(Conflict):
    """A bounded artifact GC currently fences mutations; retry unchanged."""


class MutationContention(Conflict):
    """Conditional storage conflicts exhausted the bounded local retry loop."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value):
        raise ValueError('Expected a stable identifier of 1-128 letters, digits, underscores or hyphens')
    return value


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def _etag(row):
    value = getattr(row, 'metadata', {}).get('etag')
    if not value:
        raise RuntimeError('Wave protocol requires genuine entity ETags')
    return value


class ShadowWaves:
    def __init__(self, table, library, *, clock=time.time):
        if table is None or not library:
            raise ValueError('Wave store requires a table and authenticated library')
        self.table, self.library, self.clock = table, library, clock
        self.partition = 'upload-wave-shadow-' + digest(library)

    def _row(self, key, **fields):
        return dict(PartitionKey=self.partition, RowKey=key, libraryId=self.library,
                    protocolMode='shadow', **fields)

    def _get(self, key):
        try:
            return self.table.get_entity(self.partition, key)
        except ResourceNotFoundError:
            return None

    def _required(self, key):
        row = self._get(key)
        if row is None:
            raise Conflict('Unknown session, member or wave')
        return row

    def _change(self, old, new):
        if old is None:
            return ('create', new)
        return ('update', new, dict(mode=UpdateMode.REPLACE, etag=_etag(old),
                                    match_condition=MatchConditions.IfNotModified))

    def _policy_guard(self,changes=(),*,maintenance=False):
        policy=self._get('policy')
        if policy is None:return []
        if not maintenance:
            if policy.get('cleanupState'):
                raise Conflict('Library cleanup has fenced wave mutations')
            if policy.get('gcUntil',0)>self.clock():
                raise ArtifactCleanupBusy('Upload is waiting for background cleanup to finish.')
        if any(op[1]['RowKey']=='policy' for op in changes):return []
        return [self._change(policy,dict(policy))]

    def _commit(self, control, changes, *, advance=True,maintenance=False,control_updates=None):
        changes=list(changes)
        new = dict(control or self._row('control', revision='', collectingWaveId='', tailWaveId=''))
        if advance:
            new.update(revision=uuid.uuid4().hex, updatedAt=self.clock())
        if control_updates:new.update(control_updates)
        from execution_lease import guard_operations
        self.table.submit_transaction([self._change(control, new), *changes,
            *self._policy_guard(changes,maintenance=maintenance),*guard_operations(self)])

    def _retry(self, action):
        started = time.monotonic()
        attempt = 0
        while True:
            try:
                return action()
            except (ResourceExistsError, ResourceModifiedError) as error:
                conflict = error
            except TableTransactionError as error:
                if error.status_code not in (409, 412):
                    raise
                conflict = error
            attempt += 1
            if attempt >= MAX_RETRIES and time.monotonic() - started >= MUTATION_PATIENCE_SECONDS:
                import processing_diagnostics
                processing_diagnostics.emit('wave_mutation_contention',
                    operation=getattr(action, '__qualname__', type(action).__name__).replace('.<locals>.', '.').replace('<lambda>', 'lambda')[-80:], attempts=attempt,
                    milliseconds=(time.monotonic() - started) * 1000,
                    status=getattr(conflict, 'status_code', None),
                    transaction_index=getattr(conflict, 'index', None))
                raise MutationContention('Concurrent wave mutation; retry the request') from conflict
            # Immediate retries can repeatedly lose to another request on the
            # library control row. Yield with bounded jitter; still fail closed
            # after the patience rather than weakening the conditional commit.
            time.sleep(random.uniform(0.001, min(RETRY_PAUSE_CAP_SECONDS, 0.002 * (2 ** min(attempt - 1, 8)))))

    def _page(self, prefix, after='', *, size=MAX_PAGE):
        # RowKey range + service paging: never materialize an entire library.
        query = (f"PartitionKey eq '{self.partition}' and RowKey ge '{prefix}' "
                 f"and RowKey lt '{prefix}~'")
        if after:
            query += f" and RowKey gt '{after}'"
        rows = self.table.query_entities(query, results_per_page=size)
        return list(islice(rows, size))

    @staticmethod
    def session_key(session):
        return 'session!' + identifier(session)

    @staticmethod
    def wave_key(wave):
        return 'wave!' + identifier(wave)

    @staticmethod
    def item_key(session, item):
        return 'item!' + identifier(session) + '!' + identifier(item)

    def accept_source_completion(self, intent):
        """Durably/idempotently accept an intent, without asserting readiness.

        This inbox is independent of admission timing: completion may precede
        the upload item's resolve request. Artifact qualification is separate.
        """
        from processing_completion import validate_intent
        payload = validate_intent(intent, self.library)
        artifacts_qualified = False
        if payload.get('artifactReceipt') is not None:
            from processing_receipts import ArtifactReceipts
            ArtifactReceipts(self.table, self.library).verify_reference(payload['artifactReceipt'], payload)
            artifacts_qualified = True
        body = json.dumps(payload, sort_keys=True, separators=(',', ':'))
        key = 'source-completion!' + digest([payload['photoId'], payload['revision']]) + '!' + intent['id']
        def existing():
            previous = self._get(key)
            if previous:
                if previous.get('payload') != body:
                    raise Conflict('Source completion identity cannot be rebound')
                return dict(previous)
            return None
        def run():
            policy=self._get('policy')
            if policy and (policy.get('cleanupState') or policy.get('gcUntil',0)>self.clock()):
                # Existing exact references remain idempotently acknowledgeable
                # while cleanup blocks creation of any new reference.
                previous = existing()
                if previous is not None:
                    return previous
                raise Conflict('Artifact cleanup has paused new completion references')
            row = self._row(key, completionId=intent['id'], photoId=payload['photoId'],
                processingRevision=payload['revision'], payload=body, completionQualified=False, artifactReceiptQualified=artifacts_qualified,
                acceptedAt=self.clock())
            try:
                self.table.submit_transaction([('create', row),
                    *([self._change(policy,dict(policy))] if policy else [])])
            except (ResourceExistsError, TableTransactionError) as error:
                if isinstance(error, TableTransactionError) and error.status_code != 409:
                    raise
                import processing_metrics
                processing_metrics.add(completion_inbox_create_conflicts=1)
                previous = existing()
                if previous is None:
                    raise
                return previous
            import processing_metrics
            processing_metrics.add(completion_inbox_creates=1)
            return row
        return self._retry(run)

    def open_session(self, session, declared_count, *, resumed_from='', lease_seconds=0, lifecycle_managed=False):
        key = self.session_key(session)
        if resumed_from:
            identifier(resumed_from)
            if resumed_from == session:
                raise ValueError('A session cannot resume itself')
        if type(declared_count) is not int or not 0 <= declared_count <= 1_000_000:
            raise ValueError('declaredCount must be an integer between 0 and 1000000')

        def run():
            existing = self._get(key)
            if existing:
                if existing.get('discardAbsent'):return dict(existing)
                if existing['declaredCount'] != declared_count or existing.get('resumedFromSessionId', '') != resumed_from:
                    raise Conflict('A session declaration is immutable')
                return dict(existing)
            if resumed_from:
                self._required(self.session_key(resumed_from))
            control = self._get('control')
            wave_id = (control or {}).get('collectingWaveId') or uuid.uuid4().hex
            old_wave = self._get(self.wave_key(wave_id))
            if old_wave is not None and old_wave.get('coalesced') and not _joinable(old_wave, self.clock(), coalescing()):
                # Sealed by a cap, or Vision already owns it: this session starts the successor.
                wave_id, old_wave = uuid.uuid4().hex, None
            predecessor = self._get(self.wave_key(control['tailWaveId'])) if (
                old_wave is None and control and control.get('tailWaveId')) else None
            wave = dict(old_wave or self._row(self.wave_key(wave_id), waveId=wave_id,
                predecessorWaveId=(control or {}).get('tailWaveId', ''), state='collecting',
                predecessorFrozenRevision=(predecessor or {}).get('frozenRevision', ''),
                createdAt=self.clock(), openSessions=0, sessionCount=0, memberCount=0,
                intakeEpoch=0, evaluation='', stateEnteredAt=self.clock(), lastProgressAt=self.clock()))
            if wave['state'] == 'ready':
                raise Conflict('Frozen wave cannot admit sessions')
            if wave['state'] != 'collecting':
                wave['stateEnteredAt'] = self.clock()
            wave.update(state='collecting', openSessions=wave['openSessions'] + 1,
                        sessionCount=wave['sessionCount'] + 1, intakeEpoch=wave['intakeEpoch'] + 1,
                        evaluation='', updatedAt=self.clock(), lastProgressAt=self.clock(),
                        visionPendingKey='', waitReason='intake_open')
            wave.update(noWorkProbe='',noWorkImpossible=False)
            row = self._row(key, sessionId=session, waveId=wave_id, declaredCount=declared_count,
                registeredCount=0, resolvedCount=0, state='open', resumedFromSessionId=resumed_from, manifestRevision=uuid.uuid4().hex,
                createdAt=self.clock(), lastRequestAt=self.clock(), lifecycleManaged=lifecycle_managed, **(dict(heartbeatAt=self.clock(),
                    leaseExpiresAt=self.clock()+lease_seconds) if lease_seconds else {}))
            # Session evidence is separately paged with the member manifest.
            evidence = self._row(f'e!{wave_id}!s!{session}', kind='session', sessionId=session,
                                 state='open', manifestRevision=row['manifestRevision'])
            new_control = dict(control or self._row('control', revision=''))
            new_control.update(collectingWaveId=wave_id, tailWaveId=wave_id)
            # Control fields and the admission itself must commit atomically.
            new_control.update(revision=uuid.uuid4().hex, updatedAt=self.clock())
            self.table.submit_transaction([self._change(control, new_control),
                self._change(old_wave, wave), ('create', row), ('create', evidence),*self._policy_guard()])
            return row
        return self._retry(run)

    def register(self, session, items):
        if not isinstance(items, list) or not 0 < len(items) <= REGISTER_MAX_PAGE:
            raise ValueError(f'Expected 1-{REGISTER_MAX_PAGE} manifest items per page')
        if any(not isinstance(item, dict) for item in items):
            raise ValueError('Each manifest item must be an object')
        keys = [identifier(item['itemId']) for item in items]
        if len(set(keys)) != len(keys):
            raise ValueError('Duplicate itemId in registration page')
        for item in items:
            if not isinstance(item.get('filename'), str) or not 0 < len(item['filename']) <= 1024:
                raise ValueError('Each item requires its intended filename')

        def run():
            old = self._required(self.session_key(session))
            from table_reads import read_entities
            existing_items=read_entities(self.table,self.partition,
                [self.item_key(session,item['itemId']) for item in items])
            changes = []
            for item in items:
                key = self.item_key(session, item['itemId'])
                existing = existing_items[key]
                if existing:
                    if existing['filename'] != item['filename']:
                        raise Conflict('Item identity cannot be rebound')
                    continue
                changes.append(('create', self._row(key, itemId=item['itemId'],
                    sessionId=session, waveId=old['waveId'], filename=item['filename'], outcome='reserved')))
            if not changes:
                return dict(old)
            if old['state'] != 'open' or old.get('abandoning') or (
                    old.get('leaseExpiresAt') and old['leaseExpiresAt'] <= self.clock()):
                raise Conflict('Session is closed')
            if old['registeredCount'] + len(changes) > old['declaredCount']:
                raise Conflict('Registration exceeds declared parent selection')
            row = dict(old, registeredCount=old['registeredCount'] + len(changes),
                       lastRequestAt=self.clock(), manifestRevision=uuid.uuid4().hex)
            if old.get('leaseExpiresAt'):
                from upload_session_lease import LEASE_SECONDS
                row['leaseExpiresAt'] = self.clock() + LEASE_SECONDS
            wave = self._required(self.wave_key(old['waveId']))
            control = self._required('control')
            self._commit(control, [self._change(old, row), *changes,
                self._change(wave, dict(wave, lastProgressAt=self.clock(), updatedAt=self.clock()))])
            return row
        return self._retry(run)

    def resolve(self, session, item, *, outcome, photo_id='', processing_revision='',
                filename='', required_steps=()):
        return self.resolve_many(session, [dict(item=item, outcome=outcome,
            photo_id=photo_id, processing_revision=processing_revision,
            filename=filename, required_steps=required_steps)])

    def resolve_many(self, session, resolutions):
        """Resolve up to one manifest page in one control/session transaction.

        Finalize batches used to advance the shared library control row once per
        file.  Concurrent requests then spent most of their retries colliding on
        that row.  All bindings below are validated before the atomic commit;
        exact replays remain no-ops and mixed replay/new pages only advance the
        session by the number of newly resolved items.
        """
        if not isinstance(resolutions, list) or not 0 < len(resolutions) <= MAX_PAGE:
            raise ValueError('Expected 1-20 intake resolutions per page')
        item_ids = [identifier(value.get('item', '')) for value in resolutions]
        if len(set(item_ids)) != len(item_ids):
            raise ValueError('Duplicate itemId in resolution page')
        normalized = []
        from image_utils import is_video_file
        for value, item in zip(resolutions, item_ids):
            outcome = value.get('outcome')
            photo_id = value.get('photo_id', '')
            processing_revision = value.get('processing_revision', '')
            filename = value.get('filename', '')
            required_steps = value.get('required_steps', ())
            if outcome not in ('accepted', 'duplicate', 'cancelled', 'failed'):
                raise ValueError('Invalid intake outcome')
            if outcome in ('accepted', 'duplicate'):
                if (not all(isinstance(candidate, str) and 0 < len(candidate) <= 1024
                            for candidate in (photo_id, processing_revision, filename))):
                    raise ValueError('Accepted items require immutable photo/revision identity')
                if (not isinstance(required_steps, (list, tuple)) or not 0 <= len(required_steps) <= 16
                        or (not required_steps and not is_video_file(filename))
                        or any(not isinstance(step, str) or not re.fullmatch(r'[a-z_]{1,32}', step)
                               for step in required_steps)):
                    raise ValueError('Accepted items require a processing step policy')
            normalized.append((item, dict(outcome=outcome, photoId=photo_id,
                processingRevision=processing_revision, acceptedFilename=filename,
                requiredSteps=json.dumps(sorted(set(required_steps))))))

        # The per-item and member/source reads are the bulk of an attempt's
        # storage calls, yet every write they inform is conditional (item and
        # wave rows by ETag, members and sources by create), so a stale read can
        # only lose the commit, never corrupt it. A retry therefore re-reads just
        # the shared control/session/wave rows, and refreshes the rest on every
        # REFRESH_EVERYth attempt so a stale view cannot loop until patience runs out.
        cache = {}
        attempts = [0]

        def run():
            from table_reads import read_entities
            attempts[0] += 1
            refresh = attempts[0] == 1 or attempts[0] % REFRESH_EVERY == 0
            control = self._required('control')
            old_session = self._required(self.session_key(session))
            if refresh:
                cache['items'] = read_entities(self.table, self.partition,
                    [self.item_key(session, item) for item, _ in normalized], workers=2)
            items = cache['items']
            pending = []
            for item, binding in normalized:
                old_item = items[self.item_key(session, item)]
                if old_item is None:
                    raise Conflict('Unknown session, member or wave')
                if old_item['outcome'] != 'reserved':
                    differing = [key for key, value in binding.items() if old_item.get(key) != value]
                    if differing:
                        raise IntakeBindingConflict(differing)
                else:
                    pending.append((old_item, binding))
            if not pending:
                return dict(old_session)
            if old_session['state'] != 'open':
                raise Conflict('Session is closed')
            wave_id = old_session['waveId']
            wave = self._required(self.wave_key(wave_id))
            accepted = [(item, binding) for item, binding in pending
                        if binding['outcome'] in ('accepted', 'duplicate')]
            member_keys = [f'e!{wave_id}!m!' + digest([
                binding['photoId'], binding['processingRevision']]) for _, binding in accepted]
            source_keys = ['admitted-source!' + digest([
                binding['photoId'], binding['processingRevision']]) for _, binding in accepted]
            if refresh or 'existing' not in cache or cache['existing_keys'] != (member_keys, source_keys):
                cache['existing'] = read_entities(self.table, self.partition, member_keys + source_keys,
                    workers=4, group_namespaces=True)
                cache['existing_keys'] = (member_keys, source_keys)
            existing = dict(cache['existing'])
            changes = []
            next_wave = dict(wave, lastProgressAt=self.clock(), updatedAt=self.clock())
            created_members = set()
            for old_item, binding in pending:
                changes.append(self._change(old_item, dict(old_item, **binding)))
                if binding['outcome'] not in ('accepted', 'duplicate'):
                    continue
                identity = [binding['photoId'], binding['processingRevision']]
                member_key = f'e!{wave_id}!m!' + digest(identity)
                member = existing.get(member_key)
                if member and member['requiredSteps'] != binding['requiredSteps']:
                    raise Conflict('Processing policy differs for the same revision')
                if member is None:
                    member = self._row(member_key, kind='member', waveId=wave_id,
                        photoId=binding['photoId'], processingRevision=binding['processingRevision'],
                        filename=binding['acceptedFilename'], requiredSteps=binding['requiredSteps'],
                        outcome='pending', evidenceId='', needsProjection=binding['outcome']=='accepted',
                        outstandingLeases=0, evidenceQualified=False, observedAt=0.0)
                    changes.append(('create', member))
                    existing[member_key] = member
                    created_members.add(member_key)
                    next_wave['memberCount'] += 1
                elif binding['outcome']=='accepted' and not member.get('needsProjection', True):
                    if member_key in created_members:
                        member['needsProjection'] = True
                    else:
                        next_member = dict(member, needsProjection=True)
                        changes.append(self._change(member, next_member))
                        existing[member_key] = next_member
                source_key = 'admitted-source!' + digest(identity)
                if existing.get(source_key) is None:
                    source = self._row(source_key, waveId=wave_id,
                        photoId=binding['photoId'], processingRevision=binding['processingRevision'],
                        filename=binding['acceptedFilename'])
                    changes.append(('create', source))
                    existing[source_key] = source
            row = dict(old_session, resolvedCount=old_session['resolvedCount'] + len(pending),
                       failedCount=old_session.get('failedCount', 0) + sum(binding['outcome']=='failed' for _,binding in pending),
                       cancelledCount=old_session.get('cancelledCount', 0) + sum(binding['outcome']=='cancelled' for _,binding in pending),
                       lastRequestAt=self.clock(), manifestRevision=uuid.uuid4().hex)
            if old_session.get('leaseExpiresAt') and not old_session.get('abandoning'):
                from upload_session_lease import LEASE_SECONDS
                row['leaseExpiresAt'] = self.clock() + LEASE_SECONDS
            self._commit(control, [*changes, self._change(old_session, row),
                self._change(wave, next_wave)])
            return row
        return self._retry(run)

    def close(self, session, manifest_revision, close_id, *, abandoned=False):
        identifier(close_id)

        def run():
            control = self._required('control')
            old = self._required(self.session_key(session))
            if old['state'] != 'open':
                if old.get('closeId')=='auto-complete' and old['manifestRevision']==manifest_revision and not abandoned:
                    return dict(old)
                if (old.get('closeId') == close_id and old['manifestRevision'] == manifest_revision
                        and old['state'] == ('abandoned' if abandoned else 'closed')):
                    return dict(old)
                raise Conflict('Session already closed with another request')
            if old['manifestRevision'] != manifest_revision:
                raise Conflict('Close manifest revision is stale')
            complete = (old['registeredCount'] == old['declaredCount'] and old['resolvedCount'] == old['declaredCount'])
            if abandoned and old.get('abandonScanComplete'):
                complete = old['resolvedCount'] == old['registeredCount']
            if not complete:
                raise Conflict('Declared items or reservations remain unresolved')
            row = dict(old, state='abandoned' if abandoned else 'closed', closeId=close_id,
                       closedAt=self.clock())
            wave = self._required(self.wave_key(old['waveId']))
            open_sessions = wave['openSessions'] - 1
            state = 'collecting' if open_sessions else (
                'waiting_predecessor' if wave['predecessorWaveId'] else 'processing_pending')
            next_wave = dict(wave, openSessions=open_sessions, state=state, evaluation='',
                            waitReason='intake_open' if open_sessions else (
                                'predecessor_incomplete' if wave['predecessorWaveId'] else 'processing_barrier'),
                            lastProgressAt=self.clock(), updatedAt=self.clock())
            if state != wave['state']:
                next_wave['stateEnteredAt'] = self.clock()
            if not open_sessions:
                next_wave['barrierStartedAt'] = self.clock()
            ekey = f"e!{wave['waveId']}!s!{session}"
            prior = self._required(ekey)
            evidence = dict(prior, state=row['state'], manifestRevision=manifest_revision)
            changes = []
            if state == 'processing_pending':
                outbox = self._row(f"shadow-vision!{wave['waveId']}!{wave['intakeEpoch']}",
                    waveId=wave['waveId'], intakeEpoch=wave['intakeEpoch'],
                    destination='vision', dispatchable=False, createdAt=self.clock())
                next_wave['visionPendingKey'] = outbox['RowKey']
                changes.append(('create', outbox))
            # Live intake is sealed before Vision is released. Later selections
            # join a successor; they cannot reopen a wave already doing work.
            policy=self._get('policy')
            live=bool(policy and policy.get('protocol')=='library-wave-v1')
            detach=not open_sessions and live and control.get('collectingWaveId')==wave['waveId']
            limits=coalescing()
            if not open_sessions:
                next_wave['releaseAfter']=0
                if detach and limits[0]>0:
                    now=self.clock()
                    first=wave.get('firstClosedAt',now)
                    if wave['memberCount']<limits[1] and now-first<limits[2]:
                        # Stay open to the next selection of the chain; Vision release waits out the hold.
                        detach=False
                        next_wave.update(coalesced=True,firstClosedAt=first,
                                         releaseAfter=min(now+limits[0],first+limits[2]))
            self._commit(control, [self._change(old, row), self._change(wave, next_wave),
                                   self._change(prior, evidence), *changes],
                         control_updates={'collectingWaveId':''} if detach else None)
            return row
        return self._retry(run)

    def promote_successor(self, wave_id):
        """Release Vision once the predecessor has frozen its Vision evidence.
        Clustering separately requires exact predecessor publication coverage.
        Mirrors what close() does for a wave with no predecessor -- the same target
        state and outbox shape -- so there is one processing_pending/
        visionPending transition in this module, not two parallel ones.

        Idempotent and safe to call speculatively: a wave not currently in
        `waiting_predecessor`, or whose predecessor has not exited Vision, is a
        no-op that returns the wave unchanged (not an error). Callers
        (the opt-in execution layer, or its recovery sweep) can call this on
        every `waiting_predecessor` wave they see without first checking.
        """
        identifier(wave_id)

        def run():
            control = self._required('control')
            wave = self._required(self.wave_key(wave_id))
            if wave['state'] != 'waiting_predecessor':
                return dict(wave)
            predecessor = self._get(self.wave_key(wave['predecessorWaveId']))
            if (predecessor is None or predecessor['state'] not in ('ready', 'indexing', 'complete')
                    or not predecessor.get('frozenRevision')):
                return dict(wave)
            frozen = self._get('shadow-cluster!' + predecessor['waveId'])
            # The no-work fast path has a completion receipt instead of a
            # cluster outbox. Both are durable evidence of Vision's exit.
            if (wave.get('predecessorFrozenRevision')
                    and wave['predecessorFrozenRevision'] != predecessor['frozenRevision']):
                return dict(wave)
            frozen_valid = (frozen and frozen.get('waveId') == predecessor['waveId']
                    and frozen.get('inputRevision') == predecessor['frozenRevision']
                    and frozen.get('manifestDigest') == predecessor.get('manifestDigest')
                    and frozen.get('destination') == 'cluster')
            witness = frozen if frozen_valid else self._predecessor_completion(wave)
            if witness is None:
                return dict(wave)
            next_wave = dict(wave, state='processing_pending', waitReason='',
                             predecessorFrozenRevision=predecessor['frozenRevision'],
                             predecessorVisionSatisfiedAt=self.clock(),
                             stateEnteredAt=self.clock(), lastProgressAt=self.clock(),
                             updatedAt=self.clock())
            outbox = self._row(f"shadow-vision!{wave_id}!{wave['intakeEpoch']}",
                waveId=wave_id, intakeEpoch=wave['intakeEpoch'],
                destination='vision', dispatchable=False, createdAt=self.clock())
            next_wave['visionPendingKey'] = outbox['RowKey']
            self._commit(control, [self._change(wave, next_wave), ('create', outbox),
                self._change(predecessor,dict(predecessor)),self._change(witness,dict(witness))])
            return next_wave
        return self._retry(run)

    def _predecessor_completion(self, wave):
        """Exact publication proof, independent of the Vision release gate."""
        if not wave.get('predecessorWaveId'):
            return None
        prior = self._get(self.wave_key(wave['predecessorWaveId']))
        if not prior or prior['state'] != 'complete' or not prior.get('frozenRevision'):
            return None
        proof = self._get('completion!' + prior['waveId'])
        if (not proof
                or (wave.get('predecessorFrozenRevision') and proof.get('frozenRevision') != wave['predecessorFrozenRevision'])
                or proof.get('frozenRevision') != prior['frozenRevision']
                or proof.get('requiredSetId') != prior.get('requiredPublicationId')
                or proof.get('receiptId') != prior.get('completionReceiptId')):
            return None
        return proof

    def predecessor_published(self, wave):
        return not wave.get('predecessorWaveId') or self._predecessor_completion(wave) is not None

    def commit_assignment(self, wave_id, required_publication_id, *, manifest_digest, assignment_receipt=None):
        """Commits the cluster consumer's handoff: the frozen (ready) wave's
        transition to 'indexing', binding the exact obligation-set id it
        captured via wave_publication.ObligationLedger.record_required, and
        durably releasing the indexer's stage outbox in the SAME transaction
        (same partition as the wave row, unlike the obligation manifest
        itself, which lives in its own partition and cannot share this
        transaction -- callers must call record_required first and pass its
        result here; a crash between those two calls leaves the wave in
        'ready', so the cluster consumer safely retries both idempotently).
        """
        identifier(wave_id)
        def run():
            control = self._required('control')
            wave = self._required(self.wave_key(wave_id))
            if wave['state'] == 'indexing' and wave.get('requiredPublicationId') == required_publication_id:
                if (wave.get('manifestDigest') != manifest_digest
                        or (assignment_receipt is not None and wave.get('assignmentReceiptId') != assignment_receipt)):
                    raise Conflict('Assignment replay does not match the committed receipt')
                return dict(wave)
            if wave['state'] != 'ready':
                raise Conflict('Only a frozen (ready) wave can commit its assignment')
            if not self.predecessor_published(wave):
                raise Conflict('Predecessor publication is incomplete')
            if wave.get('manifestDigest') != manifest_digest:
                raise Conflict('Assignment input no longer matches the frozen manifest')
            if assignment_receipt is not None:
                receipt = self._required(f'assignment!{wave_id}!complete')
                payload = json.loads(receipt['payload'])
                manifest = self._required(f'assignment!{wave_id}!manifest')
                manifest_payload = json.loads(manifest['payload'])
                if (payload.get('manifestId') != digest(manifest_payload)
                        or manifest.get('digest') != payload.get('manifestId')
                        or payload.get('faceCount') != manifest_payload.get('faceCount')
                        or digest(payload) != assignment_receipt or receipt.get('digest') != assignment_receipt
                        or payload.get('waveId') != wave_id or payload.get('libraryId') != self.library
                        or payload.get('frozenRevision') != wave.get('frozenRevision')):
                    raise Conflict('Assignment coverage does not match this frozen wave')
            outbox = self._row(f'shadow-index!{wave_id}', waveId=wave_id,
                inputRevision=required_publication_id, destination='index',
                dispatchable=False, createdAt=self.clock())
            next_wave = dict(wave, state='indexing', requiredPublicationId=required_publication_id,
                             indexPendingKey=outbox['RowKey'], assignmentReceiptId=assignment_receipt or '',
                             stateEnteredAt=self.clock(),
                             lastProgressAt=self.clock(), updatedAt=self.clock())
            self._commit(control, [self._change(wave, next_wave), ('create', outbox)])
            return next_wave
        return self._retry(run)

    def complete_indexing(self, wave_id, ledger):
        """Commit exact publication coverage and predecessor completion together.

        The future index-stage owner must first bind requiredPublicationId and
        enter indexing. Shadow-ready or assignment-only states cannot complete.
        """
        identifier(wave_id)
        proof = ledger.completion_proof()
        receipt_id = digest(proof)
        def run():
            control = self._required('control')
            wave = self._required(self.wave_key(wave_id))
            if (proof['libraryId'] != self.library or proof['waveId'] != wave_id
                    or proof['frozenRevision'] != wave.get('frozenRevision')
                    or proof['requiredSetId'] != wave.get('requiredPublicationId')
                    or proof.get('assignmentReceiptId','') != wave.get('assignmentReceiptId','')):
                raise Conflict('Publication coverage does not match the wave frontier')
            if wave['state'] == 'complete' and wave.get('completionReceiptId') == receipt_id:
                return dict(wave)
            if wave['state'] != 'indexing':
                raise Conflict('Only the indexing stage can commit wave completion')
            receipt = self._row('completion!' + wave_id,
                **{key: value for key, value in proof.items() if key != 'libraryId'}, receiptId=receipt_id)
            next_wave = dict(wave, state='complete', completionReceiptId=receipt_id,
                completionOutcome='applied_with_failures' if wave.get('failedMembers',0) else 'applied',
                pendingHandoffs=json.dumps(['index_maintenance', 'successor']),
                stateEnteredAt=self.clock(), lastProgressAt=self.clock(), updatedAt=self.clock())
            self._commit(control, [self._change(wave, next_wave), ('create', receipt)])
            return next_wave
        return self._retry(run)

    def pending_handoffs(self, wave):
        raw = wave.get('pendingHandoffs')
        if raw is not None:
            try:
                return json.loads(raw)
            except Exception:
                return []
        if wave.get('completionHandoffsDone'):
            return []
        if wave.get('state') in ('complete', 'cancelled'):
            return ['index_maintenance', 'successor']
        return []

    def complete_handoff(self, wave_id, handoff):
        def run():
            wave = self._required(self.wave_key(wave_id))
            pending = self.pending_handoffs(wave)
            if handoff not in pending:
                return wave
            remaining = [h for h in pending if h != handoff]
            updates = {
                'pendingHandoffs': json.dumps(remaining),
                'updatedAt': self.clock(),
            }
            if not remaining:
                updates['completionHandoffsDone'] = True
            next_wave = dict(wave, **updates)
            control = self._get('control')
            self._commit(control, [self._change(wave, next_wave)], advance=False, maintenance=True)
            return next_wave
        return self._retry(run)

    def outbox_eligible(self, wave, outbox):
        if outbox.get('destination') == 'vision':
            return (wave['state'] in ('processing_pending', 'processing')
                    and wave.get('visionPendingKey') == outbox['RowKey']
                    and wave['intakeEpoch'] == outbox.get('intakeEpoch'))
        if outbox.get('destination') == 'cluster':
            return (wave['state'] == 'ready'
                    and wave.get('frozenRevision') == outbox.get('inputRevision')
                    and self.predecessor_published(wave))
        if outbox.get('destination') == 'index':
            return (wave['state'] == 'indexing'
                    and wave.get('indexPendingKey') == outbox['RowKey']
                    and wave.get('requiredPublicationId') == outbox.get('inputRevision'))
        return False

    def set_dispatchable(self, key, *, dispatchable=True):
        """Flips an existing outbox row's `dispatchable` flag under CAS.

        Used only by the opt-in execution layer (upload_wave_execution.py),
        after it has durably recorded a real WorkStore request for this
        outbox -- never called while a wave is still in pure shadow/
        observation mode. Idempotent: setting the same value twice is a
        no-op that still returns the current row.
        """
        def run():
            control = self._required('control')
            row = self._required(key)
            wave = self._required(self.wave_key(row['waveId']))
            if dispatchable and not self.outbox_eligible(wave, row):
                raise Conflict('Stage release is no longer eligible')
            if bool(row.get('dispatchable')) == bool(dispatchable):
                return dict(row)
            updated = dict(row, dispatchable=bool(dispatchable))
            self._commit(control, [self._change(row, updated)], advance=False)
            return updated
        return self._retry(run)

    def observe(self, wave_id, photo_id, processing_revision, *, outcome, evidence_id,
                outstanding_leases=0, evidence_qualified=False):
        """Internal durable observations; not exposed as a client completion API.

        Pending observations may retract earlier observations before freeze.
        A frozen revision is immutable; corrections require a successor cohort.

        evidence_qualified marks whether the observed revision came from a
        real source-allocated processing generation (storage_utils.
        finalize_uploaded_file's processingRevision stamp) rather than the
        legacy physical-identity/hash proxy -- see upload_wave_shadow.py's
        source_identity. It is purely informational here: it does not change
        settlement/barrier behavior, only what reconcile_page reports.
        """
        identifier(wave_id)
        if outcome not in ('pending', 'settled', 'excluded', 'failed_exhausted', 'deleted'):
            raise ValueError('Invalid processing observation')
        if (not isinstance(evidence_id, str) or not 0 < len(evidence_id) <= 256
                or type(outstanding_leases) is not int or outstanding_leases < 0):
            raise ValueError('Observation requires evidence identity and nonnegative lease count')
        if outcome != 'pending' and outstanding_leases:
            raise Conflict('Unresolved processing lease blocks settlement')

        def run():
            control = self._required('control')
            wave = self._required(self.wave_key(wave_id))
            key = f'e!{wave_id}!m!' + digest([photo_id, processing_revision])
            old = self._required(key)
            if old['outcome'] in ('deleted','superseded','failed_exhausted','excluded') and old.get('evidenceQualified'):
                from wave_settlement import verified
                if verified(self,old):return dict(old)
            if (old['outcome'] == outcome and old['evidenceId'] == evidence_id
                    and old['outstandingLeases'] == outstanding_leases
                    and bool(old.get('evidenceQualified')) == bool(evidence_qualified)):
                return dict(old)
            if wave['state'] in ('ready','indexing','complete'):
                raise Conflict('Frozen wave evidence cannot change')
            row = dict(old, outcome=outcome, evidenceId=evidence_id,
                       outstandingLeases=outstanding_leases, evidenceQualified=bool(evidence_qualified),
                       observedAt=self.clock())
            self._commit(control, [self._change(old, row),
                self._change(wave, dict(wave, lastProgressAt=self.clock(), updatedAt=self.clock()))])
            return row
        return self._retry(run)

    def evaluate(self, wave_id, *, page_size=MAX_PAGE):
        """Consume one bounded manifest page; restart on concurrent mutations.

        Shadow outboxes are non-dispatchable. No worker/lease/queue release is
        implemented here, including for an all-no-op wave or a predecessor.
        """
        identifier(wave_id)
        if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE:
            raise ValueError('page_size must be between 1 and 20')

        def run():
            control = self._required('control')
            wave = self._required(self.wave_key(wave_id))
            if wave['state'] in ('collecting', 'waiting_predecessor', 'ready','indexing','complete','cancelled'):
                return dict(wave)
            evaluation = json.loads(wave.get('evaluation') or '{}')
            if evaluation.get('revision') != control['revision']:
                evaluation = dict(revision=control['revision'], after='', digest=EMPTY_DIGEST,
                    members=0, sessions=0, pending=0, leases=0, failures=0)
            rows = self._page(f'e!{wave_id}!', evaluation['after'], size=page_size)
            for row in rows:
                evaluation['digest'] = digest([evaluation['digest'], {
                    key: value for key, value in row.items() if key != 'Timestamp'}])
                evaluation['after'] = row['RowKey']
                if row['kind'] == 'session':
                    evaluation['sessions'] += 1
                    evaluation['pending'] += int(row['state'] not in ('closed', 'abandoned'))
                else:
                    evaluation['members'] += 1
                    evaluation['leases'] += row['outstandingLeases']
                    evaluation['pending'] += int(row['outcome'] == 'pending')
                    evaluation['failures'] += int(row['outcome'] == 'failed_exhausted')
            finished = len(rows) < page_size
            next_wave = dict(wave, evaluation=json.dumps(evaluation), updatedAt=self.clock())
            changes = []
            if finished:
                if evaluation['members'] != wave['memberCount'] or evaluation['sessions'] != wave['sessionCount']:
                    raise Conflict('Manifest evidence and cached counts disagree')
                next_wave.update(outstandingMembers=evaluation['pending'], outstandingLeases=evaluation['leases'],
                                 failedMembers=evaluation['failures'], lastEvaluatedAt=self.clock())
                if not evaluation['pending'] and not evaluation['leases']:
                    revision = digest([wave_id, wave['intakeEpoch'], evaluation['digest']])
                    next_wave.update(state='ready', frozenRevision=revision, manifestDigest=evaluation['digest'],
                                     waitReason='', frozenAt=self.clock(), stateEnteredAt=self.clock(),
                                     lastProgressAt=self.clock())
                    outbox = self._row('shadow-cluster!' + wave_id, waveId=wave_id,
                        inputRevision=revision, manifestDigest=evaluation['digest'],
                        destination='cluster', dispatchable=False, createdAt=self.clock())
                    changes.append(('create', outbox))
                    next_control = dict(control, revision=uuid.uuid4().hex,
                                        updatedAt=self.clock())
                    if next_control.get('collectingWaveId')==wave_id:next_control['collectingWaveId']=''
                    from execution_lease import guard_operations
                    self.table.submit_transaction([self._change(control, next_control),
                        self._change(wave, next_wave), *changes,*self._policy_guard(), *guard_operations(self)])
                    return next_wave
                next_wave.update(state='processing', evaluation='')
                if wave['state'] != 'processing':
                    next_wave['stateEnteredAt'] = self.clock()
            # Evaluation progress alone does not advance the evidence revision,
            # but CAS on control fences admission/observation during this page.
            self._commit(control, [self._change(wave, next_wave)], advance=False)
            return next_wave
        return self._retry(run)

    def status(self, wave_id):
        wave = dict(self._required(self.wave_key(wave_id)))
        now = self.clock()
        return dict(wave, ageSeconds=max(0, now - wave['createdAt']),
                    stateAgeSeconds=max(0, now - wave['stateEnteredAt']),
                    noProgressSeconds=max(0, now - wave['lastProgressAt']),
                    barrierSeconds=max(0, now - wave['barrierStartedAt']) if 'barrierStartedAt' in wave else 0)
