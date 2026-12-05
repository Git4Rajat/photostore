"""Page-batched apply for journaled wave assignment (WAVE_CLUSTER_PAGE_APPLY_ENABLED, default off).

The serial path journals, applies and marks one face at a time (about five sequential storage round
trips and an fsync per face). For a run of consecutive faces that are still exactly as frozen this module
instead: decides the run in memory, group-commits its decisions, then coalesces the effects by table and
partition (one person row per distinct person, member creates per person, face stamps in transactions),
and finally group-commits the applied markers.

Every journal key, payload and chain digest is the same as the serial path's, so a journal written by
either path resumes under either. The face stamp is still written last, so a crash after the decisions
leaves exactly the state the serial path's resume already repairs: a durable decision, some effects, no
marker, and an idempotent re-apply. See docs/clustering-page-batched-apply-design.md.

A face that is not exactly as frozen, or any face of a page that already has decisions, takes the serial
path, so curation overrides never see a journaled decision after theirs.
"""
import json
import os

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
from azure.data.tables import TableTransactionError, UpdateMode

import processing_diagnostics
import processing_metrics
import wave_assignment as wave
from faiss_assignment import _vector
from table_reads import read_entities
from upload_waves import digest
from wave_policy import source_change

TRANSACTION_ROWS = 100
TRANSACTION_BYTES = 3_000_000


def enabled():
    return os.getenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'false').lower() in ('true', '1', 'yes')


def eligible(assigner, library, face, live, embeddings):
    """True when the live row is the frozen face, with its genuine ETag, and its embedding is unchanged."""
    if live is None or not live.get('_assignment_etag'):
        return False
    if any(live.get(key) != face.get(key) for key in wave.SOURCE_FIELDS + ('rejected', 'reviewStatus')):
        return False
    if (live.get('personId') or '') != (face.get('personId') or ''):
        return False
    frozen = _vector(face.get('embedding'))
    if frozen is None:
        return True  # Excluded or preserved without an embedding: nothing is compared or written.
    actual = wave._frozen_comparison_embedding(assigner, library, live, {'embeddings': embeddings})
    return actual is not None and (actual == frozen).all()


def _chunks(operations):
    chunk, size = [], 0
    for operation in operations:
        estimate = len(json.dumps(operation[1], default=str).encode()) * 2 + 2048
        if chunk and (len(chunk) >= TRANSACTION_ROWS or size + estimate > TRANSACTION_BYTES):
            yield chunk
            chunk, size = [], 0
        chunk.append(operation)
        size += estimate
    if chunk:
        yield chunk


def _conflict(error):
    return (isinstance(error, (ResourceExistsError, ResourceModifiedError))
            or (isinstance(error, TableTransactionError) and error.status_code in (409, 412)))


def _submit(table, operations, guard):
    """One conditional transaction per chunk; a table without transactions writes the same operations singly."""
    for chunk in _chunks(operations):
        guard.check()
        if callable(getattr(table, 'submit_transaction', None)):
            table.submit_transaction(chunk)
            continue
        for operation in chunk:
            wave._write(table, operation[1], {'_assignment_etag': operation[2]['etag']} if operation[0] == 'update' else None, guard)


def _update(row, etag):
    return ('update', row, dict(mode=UpdateMode.MERGE, etag=etag, match_condition=MatchConditions.IfNotModified))


def _fold_people(assigner, library, assigned, guard, wave_id):
    """Final person rows for the run: one write per distinct person, membership folded in position order."""
    targets = {}
    for position, face, decision, identity, live in assigned:
        targets.setdefault(decision['personId'], []).append((face, decision))
    guard.check()
    existing = read_entities(assigner.person_table, library, list(targets), workers=4)
    guard.check()
    operations = []
    for target, items in targets.items():
        stored = existing.get(target)
        etag = None
        current = None
        if stored is not None:
            etag = getattr(stored, 'metadata', {}).get('etag')
            if not etag:
                raise ValueError('Wave materialization requires a genuine ETag')
            current = dict(stored)
        for face, decision in items:
            mode = wave._membership_mode(decision)
            if current is None:
                if not decision['newPerson']:
                    raise ValueError('Matched person was deleted; refusing resurrection')
                row = dict(decision['person'], assignmentOrigin=wave_id)
                if mode == wave.MEMBERSHIP_DELTA:
                    row['faceIds'] = assigner._membership({}, face['RowKey'])
            else:
                if decision['newPerson'] and current.get('assignmentOrigin') != wave_id:
                    raise ValueError('New person identity collides with another writer')
                row = wave.clean(current)
                row['faceIds'] = assigner._membership(current, face['RowKey'])
                if _vector(current.get('repEmbedding')) is None:
                    for key in ('repEmbedding', 'repEmbeddingTier', 'embeddingVersion'):
                        row[key] = decision['person'][key]
            current = row
        operations.append(('create', current) if stored is None else _update(current, etag))
    return operations


@processing_diagnostics.wave_phase('assignment_persistence')
@source_change
def _persist(assigner, library, assigned, guard, wave_id):
    # Persons, then members, then faces: the face stamp proves everything before it landed.
    _submit(assigner.person_table, _fold_people(assigner, library, assigned, guard, wave_id), guard)
    if assigner.member_table is not None:
        by_person = {}
        for position, face, decision, identity, live in assigned:
            by_person.setdefault(decision['personId'], []).append(
                wave._member_row(library, decision['personId'], face, decision, identity))
        for target, rows in by_person.items():
            for chunk in _chunks([('create', row) for row in rows]):
                guard.check()
                try:
                    if callable(getattr(assigner.member_table, 'submit_transaction', None)):
                        assigner.member_table.submit_transaction(chunk)
                        continue
                except Exception as error:
                    if not _conflict(error):
                        raise
                # An existing row (a retried page) must still belong to this library: check each one.
                for _, row, *_ in chunk:
                    wave._ensure_member(assigner, library, target, row, guard)
    faces = []
    for position, face, decision, identity, live in assigned:
        row = wave.clean(live)
        row.update(personId=decision['personId'], assignmentDecisionId=identity)
        faces.append(_update(row, live['_assignment_etag']))
    try:
        _submit(assigner.face_table, faces, guard)
    except Exception as error:
        if _conflict(error):
            # A foreground edit landed between the page read and this write. The decisions of the run are
            # journaled, so the retry cannot take a curation override: the wave fails closed (design §6).
            processing_metrics.add(cluster_page_conflicts=1)
        raise


def apply_run(run, *, journal, assigner, library, workspace, runtime, header, chain, guard, wave_id,
              compact, begin, embeddings):
    """Decide, journal and apply a run of eligible (position, face, live) triples; returns the new chain."""
    manifest = digest(header)
    decided = []
    for position, face, live in run:
        guard.check()
        decision = wave._decide(assigner, library, face, workspace, runtime, guard)
        if compact:
            decision = wave._compact_decision(decision)
        decision.update(manifestId=manifest, position=position, previousDigest=chain)
        identity = digest(decision)
        chain = digest([chain, position, identity])
        # In-memory only until journaled; a failed attempt discards the private workspace and runtime.
        wave._replay(workspace, runtime, decision, guard)
        decided.append((position, face, decision, identity, live))
    journal.put_many([(f'decision!{position:012d}', decision) for position, _, decision, _, _ in decided])
    begin()
    assigned = [item for item in decided if item[2]['outcome'] == 'assigned']
    if assigned:
        _persist(assigner, library, assigned, guard, wave_id)
    journal.put_many([(f'applied!{position:012d}', {'decisionId': identity})
                      for position, _, _, identity, _ in decided], defer=True)
    processing_metrics.add(cluster_faces_newly_resolved=len(decided), cluster_page_runs=1,
                           cluster_page_run_faces=len(decided))
    processing_diagnostics.wave_faces(processed=decided[-1][0] + 1)
    return chain
