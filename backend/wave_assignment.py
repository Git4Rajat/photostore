"""Frozen, disk-ordered wave inputs and write-ahead per-face decisions.

Table-backed journals fence each record in a stage-ownership transaction.
The mounted-file path flushes its snapshot before publishing a fenced Table
marker, then flushes decisions before conditional materialization. Both retain
compact completion receipts and create-only or genuine-ETag entity writes.

A private FAISS runtime is rebuilt from the frozen baseline on each attempt,
then committed decisions are replayed in order. No checkpoint can introduce
unrecorded candidates, and each face enters the private runtime at most once.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import asdict
from datetime import datetime
from itertools import groupby, islice
import json
import os
import sqlite3
import tempfile
import time

import processing_diagnostics
import processing_metrics
import wave_baseline
import wave_baseline_shadow

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError, ResourceExistsError, ResourceModifiedError
from azure.data.tables import TableTransactionError, UpdateMode

from clustering_wave import canonical_sort_key
from execution_lease import guard_operations
from faiss_assignment import FaissAssigner, _point, _vector, _rejected, invalidate, _LOCK
from clustering_runtime import LiveFaceIndex, RebuildNeeded
from upload_waves import digest
from table_reads import read_entities
from wave_policy import source_change


class MembershipConflict(ValueError):
    """A person-membership row already exists for this face and is not this library's.

    Failure records keep only the exception class, so a distinct class is what tells an operator the cause.
    """

JOURNAL_PAYLOAD_BYTES = 60_000
# A Table transaction holds 100 operations (one is the lease guard) and 4 MiB.
JOURNAL_TRANSACTION_ROWS = 98
JOURNAL_TRANSACTION_BYTES = 3_000_000


def encoded(value):
    def timestamp(item):
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError('Unsupported snapshot value')
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False, default=timestamp)


def clean(row):
    return json.loads(encoded({k: v for k, v in row.items() if k != '_assignment_etag'}))


class Workspace:
    """SQLite owns the full input/candidate/person maps; Python holds one row."""
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript('''
            PRAGMA cache_size=-512; PRAGMA temp_store=FILE; PRAGMA mmap_size=0;
            CREATE TABLE inputs(face TEXT PRIMARY KEY, payload TEXT, a TEXT, v TEXT,
                                d INTEGER, filename TEXT);
            CREATE TABLE candidates(face TEXT PRIMARY KEY, payload TEXT);
            CREATE TABLE people(person TEXT PRIMARY KEY, payload TEXT);
            CREATE INDEX input_order ON inputs(a,v,d,filename,face);
        ''')

    def close(self):
        self.db.close()

    def input(self, row):
        face = row['RowKey']
        key = canonical_sort_key(face, row)
        try:
            self.db.execute('INSERT INTO inputs VALUES (?,?,?,?,?,?)',
                (face, encoded(row), *key[:-1]))
        except sqlite3.IntegrityError as exc:
            raise ValueError('Duplicate face in frozen wave') from exc

    def inputs(self, after=0):
        for (payload,) in self.db.execute('SELECT payload FROM inputs ORDER BY a,v,d,filename,face LIMIT -1 OFFSET ?', (after,)):
            yield json.loads(payload)

    def put(self, table, key, row):
        column = 'person' if table == 'people' else 'face'
        self.db.execute(f'INSERT OR REPLACE INTO {table}({column},payload) VALUES (?,?)', (key, encoded(row)))

    def get(self, table, key):
        column = 'person' if table == 'people' else 'face'
        result = self.db.execute(f'SELECT payload FROM {table} WHERE {column}=?', (key,)).fetchone()
        return json.loads(result[0]) if result else None

    def rows(self, table):
        column = 'person' if table == 'people' else 'face'
        for (payload,) in self.db.execute(f'SELECT payload FROM {table} ORDER BY {column}'):
            yield json.loads(payload)

    def count(self, table):
        return self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]


class WaveAssignmentJournal:
    def __init__(self, store, wave_id, check):
        self.store, self.wave_id, self.check = store, wave_id, check
        self.prefix = 'assignment!' + wave_id + '!'

    def get(self, key):
        row = self.store._get(self.prefix + key)
        if row is None:
            return None
        body = json.loads(row['payload'])
        if digest(body) != row.get('digest'):
            raise ValueError('Corrupt wave assignment journal')
        return body

    def flush(self):
        """Table journal rows are durable per put; the file journal buffers deferred ones."""

    @processing_diagnostics.wave_phase('journal_write')
    def put(self, key, payload, *, defer=False):
        body = encoded(payload)
        if len(body.encode('utf-16-le')) > JOURNAL_PAYLOAD_BYTES:
            raise ValueError('Assignment journal row exceeds byte budget')
        row = self.store._row(self.prefix + key, payload=body, digest=digest(payload))
        def write():
            self.check()
            guards = guard_operations(self.store)
            if not guards:
                raise RuntimeError('Wave assignment requires transaction-fenced stage ownership')
            previous = self.store._get(row['RowKey'])
            if previous is not None:
                if previous.get('payload') != body:
                    raise ValueError('Immutable wave assignment journal rebound')
                return
            self.store.table.submit_transaction([('create', row), *guards])
        self.store._retry(write)
        return digest(payload)

    @processing_diagnostics.wave_phase('journal_write')
    def put_many(self, entries, *, defer=False):
        """Journal several immutable rows in order, in as few fenced transactions as the table allows.

        Same row format, idempotency and ordering as `put`: every transaction creates a prefix-ordered chunk
        together with the execution-lease guard, so a crash leaves a durable prefix and ownership loss
        rejects the chunk. A chunk that hits an existing row (a retried page) is redone one `put` at a time,
        which compares each against what is already there.
        """
        chunk, size, results = [], 0, []
        def submit():
            nonlocal chunk, size
            if chunk:
                self._create_chunk(chunk)
            chunk, size = [], 0
        for key, payload in entries:
            body = encoded(payload)
            estimate = len(body.encode('utf-16-le'))
            if estimate > JOURNAL_PAYLOAD_BYTES:
                raise ValueError('Assignment journal row exceeds byte budget')
            if chunk and (len(chunk) >= JOURNAL_TRANSACTION_ROWS or size + estimate + 2048 > JOURNAL_TRANSACTION_BYTES):
                submit()
            chunk.append((key, payload, body))
            size += estimate + 2048
            results.append(digest(payload))
        submit()
        return results

    def _create_chunk(self, chunk):
        rows = [self.store._row(self.prefix + key, payload=body, digest=digest(payload))
                for key, payload, body in chunk]
        self.check()
        guards = guard_operations(self.store)
        if not guards:
            raise RuntimeError('Wave assignment requires transaction-fenced stage ownership')
        try:
            self.store.table.submit_transaction([('create', row) for row in rows] + guards)
            return
        except (ResourceExistsError, ResourceModifiedError):
            pass
        except TableTransactionError as error:
            if error.status_code not in (409, 412):
                raise
        for key, payload, _ in chunk:
            self.put(key, payload)

    def rows(self, kind):
        prefix = self.prefix + kind + '!'
        after = ''
        while True:
            self.check()
            page = self.store._page(prefix, after)
            for row in page:
                payload = json.loads(row['payload'])
                if digest(payload) != row['digest']:
                    raise ValueError('Corrupt frozen assignment input')
                yield payload
            if len(page) < 20:
                return
            after = page[-1]['RowKey']

    @processing_diagnostics.wave_phase('snapshot_prepare')
    def prepare(self, workspace, inputs, assigner, binding, baseline_revision, baseline=None):
        """baseline is the carried artifact reference of a v3 wave; its rows are already in the workspace."""
        header = self.get('manifest')
        if header is not None:
            if header['binding'] != binding:
                raise ValueError('Frozen assignment manifest or matcher policy changed')
            for row in self.rows('input'):
                workspace.input(row)
            for row in self.rows('baseline'):
                workspace.put('candidates', row['faceId'], row)
            frozen = []
            for row in self.rows('person'):
                row = self._restore_person(row, binding)
                workspace.put('people', row['RowKey'], row)
                frozen.append(row)
            if isinstance(binding, dict) and binding.get('algorithm') == BASELINE_ALGORITHM:
                if header.get('baseline') != baseline:
                    raise ValueError('Frozen wave baseline reference changed')
                if self._description(workspace, binding, baseline, frozen) != header:
                    raise ValueError('Frozen assignment manifest coverage mismatch')
            elif self._description(workspace, binding) != header:
                raise ValueError('Frozen assignment manifest coverage mismatch')
            return header
        carried = isinstance(binding, dict) and binding.get('algorithm') == BASELINE_ALGORITHM
        if carried and baseline is None:
            raise ValueError('A carried-baseline wave needs its baseline reference')
        # A failed initial capture cannot silently switch to a different
        # library baseline. No assignment effects exist before publication.
        self.put('capture', dict(binding=binding, baselineRevision=json.loads(encoded(baseline_revision)),
                                 **(dict(baseline=baseline) if carried else {})))
        # Input iterator reads only immutable receipt snapshots, never live rows.
        for row in inputs():
            self.check()
            workspace.input(clean(row))
        # UUID5 person rows can predate their face stamps after an interrupted
        # legacy write. Freeze those too: the reference reuses them rather than
        # treating them as a new-person collision on recovery.
        parallel = os.getenv('WAVE_CLUSTER_PERSON_READ_BATCH_ENABLED', 'true').lower() in ('true', '1', 'yes')
        window_size, workers = (56, 4) if parallel else (14, 1)
        person_ids = (assigner.person_id(self.store.library, face['RowKey']) for face in workspace.inputs())
        frozen_ids = set()
        while keys := list(islice(person_ids, window_size)):
            self.check()
            people = read_entities(assigner.person_table, self.store.library, keys, workers=workers)
            self.check()
            for person_id, person in people.items():
                if person is not None:
                    workspace.put('people', person_id, clean(person))
                    frozen_ids.add(person_id)
        # Empty waves need no candidate scan; a carried baseline is the scan's result.
        if workspace.count('inputs') and not carried:
            candidates = []
            def capture_candidates():
                self.check()
                keys = [row['personId'] for row in candidates if workspace.get('people', row['personId']) is None]
                people = read_entities(assigner.person_table, self.store.library, keys, workers=workers)
                self.check()
                for person_id, person in people.items():
                    if person is not None:
                        workspace.put('people', person_id, clean(person))
                for candidate in candidates:
                    workspace.put('candidates', candidate['faceId'], dict(candidate,
                        embedding=candidate['embedding'].tolist()))
            for candidate in assigner._cold_rows(self.store.library):
                candidates.append(candidate)
                if len(candidates) == window_size:
                    capture_candidates()
                    candidates.clear()
            if candidates:
                capture_candidates()
        # Deterministic keys also detect a changed partial manifest on retry.
        batched = os.getenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'false').lower() in ('true', '1', 'yes')
        if batched:
            self.put_many((f'input!{position:012d}', row) for position, row in enumerate(workspace.inputs()))
        else:
            for position, row in enumerate(workspace.inputs()):
                self.put(f'input!{position:012d}', row)
        if carried:
            # The artifact digest protects the baseline rows; only the wave-sized rows are frozen here.
            frozen = [workspace.get('people', person_id) for person_id in sorted(frozen_ids)]
            for row in frozen:
                self._freeze_person(row, binding)
            header = self._description(workspace, binding, baseline, frozen)
        else:
            if batched:
                self.put_many(('baseline!' + digest(row['faceId']), row) for row in workspace.rows('candidates'))
            else:
                for row in workspace.rows('candidates'):
                    self.put('baseline!' + digest(row['faceId']), row)
            for row in workspace.rows('people'):
                self._freeze_person(row, binding)
            header = self._description(workspace, binding)
        # Publish only after all referenced rows are durable. No decisions yet.
        self.put('manifest', header)
        return header

    def _freeze_person(self, row, binding):
        key = 'person!' + digest(row['RowKey'])
        if (not isinstance(binding, dict) or binding.get('algorithm') not in COMPACT_FORMATS
                or len(encoded(row).encode('utf-16-le')) <= JOURNAL_PAYLOAD_BYTES):
            self.put(key, row)
            return
        membership = row.get('faceIds')
        if not isinstance(membership, str) or len(membership.encode('utf-16-le')) > 65536:
            raise ValueError('Frozen person membership exceeds storage budget')
        # Preserve exact original text, including whitespace/escaping: the
        # frozen manifest digest covers the entire original person row.
        parts = [membership[i:i + 1000] for i in range(0, len(membership), 1000)]
        for number, part in enumerate(parts):
            self.check()
            self.put(f'personmembers!{digest(row["RowKey"])}!{number:04d}',
                     dict(personId=row['RowKey'], part=number, data=part))
        self.put(key, dict(snapshotFormat='person-members-v1',
            person={k: v for k, v in row.items() if k != 'faceIds'},
            membershipParts=len(parts), membershipDigest=digest(membership)))

    def _restore_person(self, payload, binding):
        if 'RowKey' in payload:
            return payload  # Original journals and small v2 snapshots.
        if (not isinstance(binding, dict) or binding.get('algorithm') not in COMPACT_FORMATS
                or payload.get('snapshotFormat') != 'person-members-v1'):
            raise ValueError('Unsupported frozen person encoding')
        person = dict(payload['person'])
        count = payload.get('membershipParts')
        if type(count) is not int or not 1 <= count <= 64 or 'faceIds' in person:
            raise ValueError('Invalid frozen person membership parts')
        parts = []
        for number in range(count):
            self.check()
            part = self.get(f'personmembers!{digest(person["RowKey"])}!{number:04d}')
            if (part is None or part.get('personId') != person['RowKey']
                    or part.get('part') != number or not isinstance(part.get('data'), str)
                    or len(part['data']) > 1000):
                raise ValueError('Missing or invalid frozen person membership part')
            parts.append(part['data'])
        membership = ''.join(parts)
        if (len(membership.encode('utf-16-le')) > 65536
                or digest(membership) != payload.get('membershipDigest')):
            raise ValueError('Frozen person membership digest mismatch')
        return dict(person, faceIds=membership)

    @staticmethod
    def _description(workspace, binding, baseline=None, people=None):
        chain = digest(['assignment-manifest-v1', binding])
        if baseline is None:
            sections = [('person', workspace.rows('people')),
                        ('baseline', workspace.rows('candidates')), ('input', workspace.inputs())]
        else:
            # Carried baseline: the reference stands for the rows; only the wave's own people are listed.
            chain = digest([chain, 'baseline-ref', baseline])
            sections = [('person', sorted(people, key=lambda row: row['RowKey'])), ('input', workspace.inputs())]
        for kind, rows in sections:
            for row in rows:
                chain = digest([chain, kind, row])
        header = dict(schemaVersion=1, binding=binding, digest=chain, faceCount=workspace.count('inputs'),
            baselineCount=workspace.count('candidates') if baseline is None else baseline['faceCount'],
            personCount=workspace.count('people') if baseline is None else len(people))
        if baseline is not None:
            header['baseline'] = baseline
        return header

    def decision(self, position):
        return self.get(f'decision!{position:012d}')

    def applied(self, position, decision_id):
        row = self.get(f'applied!{position:012d}')
        if row is not None and row != {'decisionId': decision_id}:
            raise ValueError('Applied marker does not cover this decision')
        return row is not None

    def finish(self, header, chain):
        receipt = dict(waveId=self.wave_id, libraryId=self.store.library,
            frozenRevision=header['binding']['frozenRevision'], manifestId=digest(header),
            faceCount=header['faceCount'], decisionDigest=chain)
        return self.put('complete', receipt)


def _runtime_rows(workspace, guard):
    for row in workspace.rows('candidates'):
        guard.check()
        yield row


LEGACY_ALGORITHM = 'canonical-faiss-v1'
COMPACT_ALGORITHM = 'canonical-faiss-v2-membership-delta'
BASELINE_ALGORITHM = 'canonical-faiss-v3-baseline-ref'
COMPACT_FORMATS = (COMPACT_ALGORITHM, BASELINE_ALGORITHM)
MEMBERSHIP_DELTA = 'append-face-v1'


def _compact_decision(decision):
    if decision['outcome'] == 'assigned':
        decision = dict(decision, membershipMode=MEMBERSHIP_DELTA,
                        person={k: v for k, v in decision['person'].items() if k != 'faceIds'})
    return decision


def _membership_mode(decision):
    mode = decision.get('membershipMode')
    if mode not in (None, MEMBERSHIP_DELTA):
        raise ValueError('Unsupported assignment membership encoding')
    if mode is not None and decision['outcome'] == 'assigned' and 'faceIds' in decision['person']:
        raise ValueError('Compact assignment contains a membership snapshot')
    return mode


@processing_diagnostics.wave_phase('matching')
def _decide(assigner, library, face, workspace, runtime, guard):
    face_id = face['RowKey']
    result = dict(faceId=face_id, inputDigest=digest(face), outcome='excluded', person=None,
                  newPerson=False, candidate=None)
    if _rejected(face):
        return result
    if face.get('personId'):
        result.update(outcome='preserved', personId=face['personId'])
        return result
    vector = _vector(face.get('embedding'))
    if not assigner._allowed(face) or vector is None:
        return result
    tier, version = assigner.tier(face), assigner.version(face)
    if runtime.needs_rebuild:
        guard.check()
        runtime.rebuild()
        guard.check()
    def valid(face_id, person_id):
        candidate = workspace.get('candidates', face_id)
        return (candidate is not None and candidate['personId'] == person_id
                and candidate['tier'] == tier and candidate['embeddingVersion'] == version
                and workspace.get('people', person_id) is not None)
    person, is_new = assigner.choose_person(library, face_id, vector, tier, version,
        runtime, valid, lambda pid: workspace.get('people', pid))
    person_id = person['RowKey']
    person['faceIds'] = assigner._membership(person, face_id)
    if _vector(person.get('repEmbedding')) is None:
        person.update(repEmbedding=json.dumps(vector.tolist()), repEmbeddingTier=tier, embeddingVersion=version)
    result.update(outcome='assigned', personId=person_id, person=clean(person), newPerson=is_new,
        candidate=dict(faceId=face_id, personId=person_id, embedding=vector.tolist(), tier=tier, embeddingVersion=version))
    return result


def _write(table, row, previous, guard):
    guard.check()
    if previous is None:
        table.create_entity(row)
    else:
        version = previous.get('_assignment_etag')
        if not version:
            raise ValueError('Wave materialization requires a genuine ETag')
        table.update_entity(row, mode=UpdateMode.MERGE, etag=version,
                            match_condition=MatchConditions.IfNotModified)


SOURCE_FIELDS = ('filename', 'sourcePhotoId', 'processingRevision', 'processingGeneration',
                 'processingFence', 'embeddingVersion', 'alignmentMethod')


@processing_diagnostics.wave_phase('curation_check')
def _curation_override(journal, position, assigner, library, face, decision, guard, observed=None):
    """Witness foreground curation before an unapplied decision takes effect.

    No later decision can exist past this position's missing applied marker.
    The override participates in the decision chain, and never changes source
    identity, embeddings, the frozen manifest or an already-applied decision.
    """
    key=f'curation!{position:012d}'
    previous=journal.get(key)
    if previous is not None:
        if previous.get('originalDecisionId')!=digest(decision):
            raise ValueError('Curation witness belongs to another assignment decision')
        return previous
    if journal.get(f'applied!{position:012d}') is not None:return decision
    guard.check()
    if observed is not None and 'face' in observed:
        live = observed['face']  # Page prefetch: same ETag-carrying row, one batched read per page.
    else:
        live=_point(assigner.face_table,library,face['RowKey'])
    if observed is not None: observed['face'] = live
    if live is None or any(live.get(k)!=face.get(k) for k in SOURCE_FIELDS):return decision
    changed=(any(live.get(k)!=face.get(k) for k in ('rejected','reviewStatus'))
             or (live.get('personId') or '') not in ((face.get('personId') or ''),(decision.get('personId') or '')))
    if not changed:return decision
    if journal.decision(position+1) is not None:
        raise ValueError('Cannot override curation after dependent decisions')
    override=dict(decision,outcome='curated',candidate=None,person=None,
        originalDecisionId=digest(decision),
        curationWitness={k:live.get(k) for k in ('personId','rejected','reviewStatus','_assignment_etag')})
    journal.put(key,override)
    return override


@processing_diagnostics.wave_phase('curation_prefetch')
def _prefetch_live_faces(assigner, library, journal, faces, guard):
    """Read each unapplied face's live row for a page in a few parallel batched queries.

    Replaces a sequential point read per face. The rows keep their genuine ETags, so a foreground
    edit between this read and the face's conditional write still rejects that write: an earlier
    observation is only ever more cautious, never able to overwrite curation.
    """
    if os.getenv('WAVE_CLUSTER_LIVE_FACE_PREFETCH_ENABLED', 'true').lower() not in ('true', '1', 'yes'):
        return {}
    keys = [face['RowKey'] for position, face in faces
            if journal is None or journal.get(f'applied!{position:012d}') is None]
    if len(keys) < 2:
        return {}
    guard.check()
    rows = read_entities(assigner.face_table, library, keys, workers=4)
    guard.check()
    live = {}
    for key, row in rows.items():
        if row is None:
            live[key] = None
            continue
        etag = getattr(row, 'metadata', {}).get('etag')
        if etag:
            # Without a genuine ETag the face falls back to its own point read.
            live[key] = dict(row, _assignment_etag=etag)
    return live


def _inline_embedding_missing(face):
    value = face.get('embedding')
    return value is None or value == '' or value == [] or value == '[]'


@processing_diagnostics.wave_phase('curation_prefetch')
def _prefetch_embeddings(assigner, library, live, guard):
    """Batch-read the embedding rows that `_apply` would otherwise fetch one point read per face.

    Only faces whose own row carries no inline embedding need the side table, exactly the case
    `FaissAssigner._embedding` falls back on. Absent rows map to None, matching that fallback.
    """
    if (assigner.embedding_table is None
            or os.getenv('WAVE_CLUSTER_EMBEDDING_PREFETCH_ENABLED', 'true').lower() not in ('true', '1', 'yes')):
        return {}
    keys = [key for key, row in live.items() if row is not None and _inline_embedding_missing(row)]
    if len(keys) < 2:
        return {}
    guard.check()
    rows = read_entities(assigner.embedding_table, library, keys, workers=4)
    guard.check()
    return {key: (row.get('embedding') if row is not None else None) for key, row in rows.items()}


def _frozen_comparison_embedding(assigner, library, live, observed):
    """The live face's embedding, from the page prefetch when it holds one."""
    fetched = (observed or {}).get('embeddings')
    if fetched is not None and live['RowKey'] in fetched and _inline_embedding_missing(live):
        return assigner._embedding(library, dict(live, embedding=fetched[live['RowKey']]))
    return assigner._embedding(library, live)


def _member_row(library, target, face, decision, decision_id):
    return dict(PartitionKey=target, RowKey=face['RowKey'], userId=library,
                addedAt=decision['person'].get('createdAt') or '', assignmentDecisionId=decision_id)


def _ensure_member(assigner, library, target, row, guard):
    try:
        # Most assignments create a member. Create-only is the absence
        # test; a conflict must still validate existing membership.
        _write(assigner.member_table, row, None, guard)
    except ResourceExistsError:
        member = _point(assigner.member_table, target, row['RowKey'])
        if member is None or member.get('userId') != library:
            raise MembershipConflict('Person membership belongs to another library')


@processing_diagnostics.wave_phase('assignment_persistence')
@source_change
def _apply(assigner, library, face, decision, decision_id, guard, wave_id, observed=None):
    # These writes belong to the wave's downstream publication. Keep source
    # admission and coverage reservations, but do not schedule independent
    # maintenance before/after every face/person mutation. Scope only this
    # materialization call; foreground callers keep their ordinary policy.
    mode = _membership_mode(decision)
    if decision['outcome'] == 'excluded':
        return
    # Reuse the curation witness with its genuine ETag. A later face edit
    # rejects the conditional write; never reread and upgrade that ETag.
    live = observed['face'] if observed is not None and 'face' in observed else _point(assigner.face_table, library, face['RowKey'])
    if live is None:
        raise ValueError('Frozen face was deleted before assignment')
    # Source replacement and curation must not be overwritten by old work.
    for key in SOURCE_FIELDS:
        if live.get(key) != face.get(key):
            raise ValueError('Frozen face source or curation changed')
    if decision['outcome']=='curated':
        actual=_frozen_comparison_embedding(assigner,library,live,observed)
        frozen=_vector(face.get('embedding'))
        if actual is None or frozen is None or not (actual==frozen).all():
            raise ValueError('Frozen face embedding changed')
        return  # Explicit witnessed preservation, never an assignment success.
    for key in ('rejected','reviewStatus'):
        if live.get(key)!=face.get(key):
            raise ValueError('Face curation raced materialization; retry with a witness')
    if live.get('assignmentDecisionId') == decision_id:
        return  # Face is written last; its stamp proves prerequisite effects landed.
    expected = face.get('personId') or ''
    current = live.get('personId') or ''
    if current not in (expected, decision['personId']):
        raise ValueError('Face ownership was curated after the manifest froze')
    if decision['outcome'] == 'preserved':
        if current != expected:
            raise ValueError('Preserved face ownership changed')
        return
    actual = _frozen_comparison_embedding(assigner, library, live, observed)
    frozen = _vector(face.get('embedding'))
    if actual is None or frozen is None or not (actual == frozen).all():
        raise ValueError('Frozen face embedding changed')
    target = decision['personId']
    person = _point(assigner.person_table, library, target)
    if person is None:
        if not decision['newPerson']:
            raise ValueError('Matched person was deleted; refusing resurrection')
        person_row = dict(decision['person'], assignmentOrigin=wave_id)
        if mode == MEMBERSHIP_DELTA:
            person_row['faceIds'] = assigner._membership({}, face['RowKey'])
    else:
        if decision['newPerson'] and person.get('assignmentOrigin') != wave_id:
            raise ValueError('New person identity collides with another writer')
        person_row = clean(person)
        person_row['faceIds'] = assigner._membership(person, face['RowKey'])
        if _vector(person.get('repEmbedding')) is None:
            for key in ('repEmbedding', 'repEmbeddingTier', 'embeddingVersion'):
                person_row[key] = decision['person'][key]
    _write(assigner.person_table, person_row, person, guard)
    if assigner.member_table is not None:
        _ensure_member(assigner, library, target, _member_row(library, target, face, decision, decision_id), guard)
    face_row = clean(live)
    face_row.update(personId=target, assignmentDecisionId=decision_id)
    _write(assigner.face_table, face_row, live, guard)


@processing_diagnostics.wave_phase('runtime_update')
def _replay(workspace, runtime, decision, guard):
    mode = _membership_mode(decision)
    candidate = decision.get('candidate')
    if candidate is None:
        return
    # Primary-keyed state protects even an accidental second replay in one run.
    previous = workspace.get('candidates', candidate['faceId'])
    if previous != candidate:
        if runtime.needs_rebuild:
            guard.check()
            runtime.rebuild()
            guard.check()
        try:
            runtime.upsert(candidate['faceId'], candidate['personId'], candidate['embedding'],
                           candidate['tier'], candidate['embeddingVersion'])
        except RebuildNeeded:
            guard.check()
            runtime.rebuild()
            guard.check()
            runtime.upsert(candidate['faceId'], candidate['personId'], candidate['embedding'],
                           candidate['tier'], candidate['embeddingVersion'])
        workspace.put('candidates', candidate['faceId'], candidate)
    person = decision['person']
    if mode == MEMBERSHIP_DELTA:
        previous = workspace.get('people', decision['personId'])
        if previous is None and not decision['newPerson']:
            raise ValueError('Compact assignment lost its frozen person baseline')
        person = dict(person, faceIds=FaissAssigner._membership(previous or {}, decision['faceId']))
    workspace.put('people', decision['personId'], person)


@contextmanager
def _assignment_lock(assigner, library):
    with ExitStack() as stack:
        with processing_diagnostics.wave_phase_scope('lease_wait'):
            stack.enter_context(_LOCK)
            guard = stack.enter_context(assigner._assignment_lease(library))
        yield guard


class AssignmentYield(RuntimeError):
    """A journal-safe continuation after a bounded amount of new work."""


def _baseline_taint(journal, token, recorded):
    """True when the library may have changed since this wave's workspace last matched it.

    A carried baseline is only reusable if nothing but this wave touched the library between its
    capture and its end: each slice records the token it ended with, and the next slice must start
    from exactly that token. A crash after the first write also lands here, conservatively.
    """
    if recorded is None:
        return False
    expected = None
    for row in journal.rows('slicetoken'):
        expected = row['token']
    if expected is None:
        expected = json.loads(encoded(recorded.get('baselineRevision') or
                                      (journal.get('capture') or {}).get('baselineRevision')))
    return expected != token


def _record_slice_token(journal, token):
    if token is not None:
        # A retried slice may end with another token, so the key is unique per attempt, ordered by time.
        journal.put(f'slicetoken!{time.time_ns():020d}', dict(token=token))


def run_frozen_assignment(store, wave, assigner, inputs, check, *, page_size=128, progress=lambda count: None, local_journal=False, should_yield=lambda: False):
    """One logical pass; page_size changes neither decisions nor recovery IDs.

    inputs is a callable yielding frozen face dictionaries, used only while
    publishing the initial manifest. Resume loads the durable manifest instead.
    Metadata/index publication belongs to the downstream index stage.
    """
    if type(page_size) is not int or not 1 <= page_size <= 128:
        raise ValueError('Assignment page size must be between 1 and 128')
    if not isinstance(assigner, FaissAssigner):
        raise TypeError('Wave execution requires the snapshot-aware FaissAssigner path')
    config = assigner.config
    binding = dict(libraryId=store.library, waveId=wave['waveId'],
        frozenRevision=wave['frozenRevision'], manifestDigest=wave['manifestDigest'],
        algorithm=COMPACT_ALGORITHM, threshold=config.threshold, margin=config.margin,
        candidates=config.candidates, nprobe=config.nprobe, deltaLimit=config.delta_limit,
        threads=config.threads, indexConfig=asdict(config.index_config))
    # Keep the existing library assignment lease/lock: legacy assignments cannot
    # race baseline capture or a wave's materialization within the same owner.
    with _assignment_lock(assigner, store.library) as library_guard:
        class Guard:
            def check(self):
                check(); library_guard.check()

            def boundary(self):
                getattr(check, "boundary", check)()
                library_guard.check()
        guard = Guard()
        guard.check()
        invalidate(store.library)  # A wave never publishes a partial legacy cache.
        with tempfile.TemporaryDirectory(prefix='photostore-wave-', dir=config.work_dir) as directory:
            workspace = Workspace(directory + '/manifest.sqlite3')
            runtime = None
            resources = ExitStack()
            try:
                from wave_assignment_files import assignment_journal
                with processing_diagnostics.wave_phase_scope('journal_open'):
                    journal = resources.enter_context(assignment_journal(store, wave['waveId'], check,
                        share=assigner.config.checkpoint_dir if local_journal else None, local=directory))
                # Continue existing captures in their original format. A v2
                # binding makes older workers fail closed instead of ignoring
                # compact membership deltas during replay/rollback.
                recorded = journal.get('manifest') or journal.get('capture')
                if (recorded is not None and isinstance(recorded.get('binding'), dict)
                        and recorded['binding'].get('algorithm') in (LEGACY_ALGORITHM, BASELINE_ALGORITHM)):
                    binding['algorithm'] = recorded['binding']['algorithm']
                carried = binding['algorithm'] == BASELINE_ALGORITHM
                baseline = recorded.get('baseline') if carried else None
                token = wave_baseline.token(library_guard) if wave_baseline.enabled() else None
                if recorded is None and token is not None:
                    # Fresh wave: reuse the previous wave's end state when it is provably still the library.
                    with processing_diagnostics.wave_phase_scope('baseline_open'):
                        opened, miss = wave_baseline.open_baseline(config, store.library, workspace, directory,
                            current_token=token, wanted_policy=wave_baseline.policy(binding))
                    processing_diagnostics.emit('cluster_baseline', wave_id=wave['waveId'],
                                                outcome='carried' if opened else miss)
                    if opened:
                        baseline, runtime = opened
                        binding['algorithm'] = BASELINE_ALGORITHM
                        carried = True
                elif carried:
                    # An in-flight carried wave resumes against exactly the artifact it froze.
                    with processing_diagnostics.wave_phase_scope('baseline_open'):
                        opened, miss = wave_baseline.open_baseline(config, store.library, workspace, directory,
                            sha=baseline['artifactSha256'])
                    if not opened:
                        raise ValueError('Frozen wave baseline is unavailable: ' + str(miss))
                    runtime = opened[1]
                taint = _baseline_taint(journal, token, recorded) if token is not None else True
                resumed = None
                if not carried:
                    from wave_assignment_resume import restore
                    with processing_diagnostics.wave_phase_scope('resume_restore'):
                        resumed = restore(journal, workspace, binding, directory, config)
                if resumed is not None:
                    processing_metrics.add(cluster_resume_hits=1)
                    header, runtime, position, chain = resumed
                else:
                    processing_metrics.add(cluster_resume_misses=1)
                    header = journal.prepare(workspace, inputs, assigner, binding,
                        getattr(library_guard, 'checkpoint_revision', None), baseline)
                    if not carried:
                        wave_baseline_shadow.check_capture(config, store.library, wave['waveId'],
                                                           library_guard, workspace)
                    guard.check()
                    if runtime is None:
                        runtime = LiveFaceIndex(directory + '/runtime', config=config.index_config,
                            candidates=config.candidates, nprobe=config.nprobe,
                            delta_limit=config.delta_limit, threads=config.threads)
                        with processing_diagnostics.wave_phase_scope('runtime_build'):
                            runtime.build(_runtime_rows(workspace, guard))
                    position, chain = 0, digest(['wave-decisions-v1', digest(header)])
                processing_diagnostics.wave_faces(total=header['faceCount'])
                guard.check()
                begun = False
                materialized = False
                from automatic_index_updates import wave_assignment_coverage
                import wave_assignment_batch as batch
                ordered = enumerate(workspace.inputs(after=position), start=position)
                for _, page in groupby(ordered, key=lambda item: item[0] // page_size):
                    guard.boundary()
                    workspace.db.commit()
                    page = list(page)
                    # A page with no decisions yet (prefix order: decisions are only ever appended) can be applied
                    # in batches; a resumed page keeps the serial path, which owns the curation override rules.
                    batched = (batch.enabled() and len(page) > 1 and journal.decision(page[0][0]) is None)
                    prefetched = _prefetch_live_faces(assigner, store.library, None if batched else journal, page, guard)
                    batched = batched and bool(prefetched)
                    embeddings = _prefetch_embeddings(assigner, store.library, prefetched, guard)
                    run = []

                    def serial(position, face):
                        nonlocal chain, begun, materialized
                        decision = journal.decision(position)
                        if decision is None:
                            decision = _decide(assigner, store.library, face, workspace, runtime, guard)
                            if binding['algorithm'] in COMPACT_FORMATS:
                                decision = _compact_decision(decision)
                            decision.update(manifestId=digest(header), position=position, previousDigest=chain)
                            journal.put(f'decision!{position:012d}', decision)
                        if (decision['faceId'] != face['RowKey'] or decision['inputDigest'] != digest(face)
                                or decision.get('manifestId') != digest(header)
                                or decision.get('position') != position or decision.get('previousDigest') != chain):
                            raise ValueError('Decision is bound to another frozen face')
                        observed = {'face': prefetched[face['RowKey']]} if face['RowKey'] in prefetched else {}
                        if embeddings:
                            observed['embeddings'] = embeddings
                        decision = _curation_override(journal,position,assigner,store.library,face,decision,guard,observed)
                        identity = digest(decision)
                        if not journal.applied(position, identity):
                            begin()
                            _apply(assigner, store.library, face, decision, identity, guard, wave['waveId'],observed)
                            # Idempotent: the face stamp proves the effects landed, so this marker may
                            # reach disk with the next decision's flush (or the page-end flush).
                            journal.put(f'applied!{position:012d}', {'decisionId': identity}, defer=True)
                            processing_metrics.add(cluster_faces_newly_resolved=1)
                            materialized = True
                        else:
                            processing_metrics.add(cluster_faces_replayed=1)
                        _replay(workspace, runtime, decision, guard)
                        chain = digest([chain, position, identity])
                        processing_diagnostics.wave_faces(processed=position + 1)

                    def begin():
                        nonlocal begun
                        if not begun:
                            library_guard.begin_assignment()
                            begun = True

                    def flush_run():
                        nonlocal chain, materialized
                        if run:
                            chain = batch.apply_run(run, journal=journal, assigner=assigner, library=store.library,
                                workspace=workspace, runtime=runtime, header=header, chain=chain, guard=guard,
                                wave_id=wave['waveId'], compact=binding['algorithm'] in COMPACT_FORMATS,
                                begin=begin, embeddings=embeddings)
                            materialized = True
                            run.clear()

                    with wave_assignment_coverage(store.library, assigner.face_table,
                            assigner.person_table, guard.check, max_faces=page_size):
                        for position, face in page:
                            guard.check()
                            live = prefetched.get(face['RowKey'])
                            if batched and batch.eligible(assigner, store.library, face, live, embeddings):
                                run.append((position, face, live))
                                continue
                            flush_run()
                            if batched:
                                processing_metrics.add(cluster_page_serial_faces=1)
                            serial(position, face)
                        flush_run()
                    journal.flush()
                    # Coverage must close successfully before recording execution
                    # progress or saving a resumable page. Replay alone is not
                    # new work and must not rewind the durable execution cursor.
                    if materialized:
                        with processing_diagnostics.wave_phase_scope('checkpoint'):
                            progress(position + 1)
                    if materialized and position + 1 < header['faceCount'] and should_yield():
                        if wave_baseline.enabled():
                            _record_slice_token(journal, wave_baseline.token(library_guard))
                        # A carried wave's resume state is the artifact plus the journaled decisions: replaying
                        # them is wave-sized, copying the workspace would be library-sized.
                        if not carried:
                            from wave_assignment_resume import save
                            with processing_diagnostics.wave_phase_scope('resume_save'):
                                save(journal, workspace, runtime, header, position + 1, chain, directory)
                        raise AssignmentYield('Cluster assignment checkpointed for continuation')
                    materialized = False
                guard.check()
                if not carried:
                    wave_baseline_shadow.record_end_state(config, store.library, wave['waveId'],
                                                          library_guard, workspace)
                if wave_baseline.enabled():
                    end_token = wave_baseline.token(library_guard)
                    if taint or end_token is None:
                        processing_diagnostics.emit('cluster_baseline_saved', wave_id=wave['waveId'],
                                                    skipped='library_changed_between_slices')
                    else:
                        with processing_diagnostics.wave_phase_scope('baseline_save'):
                            staged = wave_baseline.stage(config, store.library, wave['waveId'], end_token,
                                                         binding, workspace, runtime, directory,
                                                         chain=(baseline.get('chain', 0) + 1) if carried else 0)
                            guard.check()  # Never publish a baseline after losing the library lease.
                            wave_baseline.publish(staged, wave['waveId'])
                return journal.finish(header, chain)
            finally:
                if runtime is not None:
                    runtime.close()
                resources.close()
                workspace.close()
                invalidate(store.library)
