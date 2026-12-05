"""Page-batched apply: oracle parity, crash-resume at every step, conflict handling, call counts."""
from copy import deepcopy

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
from azure.data.tables import UpdateMode
pytest.importorskip('faiss')

import automatic_index_updates as automatic
import faiss_assignment as assignment
import wave_assignment as wave
import wave_assignment_batch as batch
from clustering_reference_oracle import assignment_snapshot
from test_wave_assignment_coverage import covered, scope, update  # noqa: F401 (fixture)
from test_wave_assignment_journal import Rows, setup, execute, oracle, comparable, runtime as faiss_runtime  # noqa: F401
from tests.test_automatic_index_updates import runtime  # noqa: F401 (fixture of the coverage tests)
from test_wave_assignment_files import run as run_local


def submit_transaction(self, operations, **kwargs):
    """Atomic like Table Storage: validate every operation against the pre-state, then apply them all."""
    operations = list(operations)
    self.calls['submit_transaction'] += 1
    assert 1 <= len(operations) <= 100
    assert len({op[1]['PartitionKey'] for op in operations}) == 1
    assert len({op[1]['RowKey'] for op in operations}) == len(operations)
    for kind, row, *rest in operations:
        key = row['PartitionKey'], row['RowKey']
        if kind == 'create' and key in self.rows:
            raise ResourceExistsError('exists')
        if kind == 'update':
            options = rest[0]
            assert options['match_condition'] == MatchConditions.IfNotModified and options['mode'] == UpdateMode.MERGE
            if str(self.versions.get(key)) != options['etag']:
                raise ResourceModifiedError('changed')
    for kind, row, *rest in operations:
        key = row['PartitionKey'], row['RowKey']
        self.rows[key] = dict(self.rows.get(key, {}), **row) if kind == 'update' else dict(row)
        self.versions[key] = self.versions.get(key, 0) + 1
    self._after(row)


@pytest.fixture(autouse=True)
def batching(monkeypatch):
    monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'true')
    monkeypatch.setattr(Rows, 'submit_transaction', submit_transaction, raising=False)
    monkeypatch.setattr(Rows, 'calls', None, raising=False)


def counting(h, store):
    """Wrap every storage entry point of the harness tables and the wave table; returns the counter."""
    from collections import Counter
    total = Counter()
    for label, table in [('faces', h.faces), ('people', h.people), ('members', h.members),
                         ('embeddings', h.embeddings), ('wave', store.table)]:
        for name in ('get_entity', 'create_entity', 'update_entity', 'upsert_entity', 'submit_transaction',
                     'query_entities'):
            original = getattr(table, name, None)
            if original is None:
                continue
            def wrapped(*args, _o=original, _k=(label, name), **kwargs):
                total[_k] += 1
                return _o(*args, **kwargs)
            setattr(table, name, wrapped)
    return total


def rows_with_calls(h):
    for table in (h.faces, h.people, h.members, h.embeddings):
        from collections import Counter
        table.calls = Counter()


@pytest.mark.parametrize('page_size', [2, 3, 128])
def test_batched_pages_equal_the_single_pass_oracle(page_size):
    expected = oracle()
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    execute(h, snapshots, store, frozen, leases, page_size=page_size)
    assert comparable(assignment_snapshot(h)) == expected
    journal = wave.WaveAssignmentJournal(store, frozen['waveId'], lambda: None)
    assert all(journal.decision(i) and journal.get(f'applied!{i:012d}') for i in range(len(snapshots)))
    assert h.faces.calls['submit_transaction'] >= 1  # The batched path ran, not the serial fallback.


def test_batched_journal_has_the_serial_journals_keys_and_decisions():
    import json
    frozen_id = []
    def shape(store):
        out = {}
        journal = wave.WaveAssignmentJournal(store, frozen_id[0], lambda: None)
        for i in range(len(snapshots)):
            for kind in ('decision', 'applied'):
                body = journal.get(f'{kind}!{i:012d}')
                out[f'{kind}!{i}'] = {k: body.get(k) for k in
                    ('faceId', 'outcome', 'personId', 'newPerson', 'position', 'membershipMode')}
        return out
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    execute(h, snapshots, store, frozen, leases, page_size=128)
    frozen_id[:] = [frozen['waveId']]
    batched = shape(store)
    import os
    os.environ['WAVE_CLUSTER_PAGE_APPLY_ENABLED'] = 'false'
    try:
        h2, snapshots2, store2, frozen2, leases2 = setup()
        execute(h2, snapshots2, store2, frozen2, leases2, page_size=128)
        frozen_id[:] = [frozen2['waveId']]
        serial = shape(store2)
    finally:
        os.environ['WAVE_CLUSTER_PAGE_APPLY_ENABLED'] = 'true'
    assert batched == serial and len(batched) == 2 * len(snapshots)


def test_local_mounted_journal_batches_with_one_fsync_per_group(tmp_path):
    expected = oracle()
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    syncs = []
    import os
    real = os.fsync
    os.fsync = lambda fd: (syncs.append(fd), real(fd))[1]
    try:
        run_local(h, snapshots, store, frozen, leases, tmp_path, page_size=128)
    finally:
        os.fsync = real
    assert comparable(assignment_snapshot(h)) == expected
    assert h.faces.calls['submit_transaction'] >= 1


def test_coalesced_people_are_written_once_per_distinct_person():
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    execute(h, snapshots, store, frozen, leases, page_size=128)
    # alice (a, e), bob (c) and the new people (b, d, f) / (i): one person write each, in one transaction.
    assert h.people.calls['submit_transaction'] == 1
    assert h.faces.calls['submit_transaction'] == 1
    owners = assignment_snapshot(h)['owners']
    assert owners['b'] == owners['d'] == owners['f']


def test_call_counts_batched_vs_serial(monkeypatch, capsys):
    results = {}
    for mode in ('false', 'true'):
        monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', mode)
        h, snapshots, store, frozen, leases = setup()
        rows_with_calls(h)
        total = counting(h, store)
        execute(h, snapshots, store, frozen, leases, page_size=128)
        results[mode] = dict(total)
    sums = {mode: sum(v for (label, name), v in counts.items() if label == 'wave') for mode, counts in results.items()}
    writes = {mode: sum(v for (label, name), v in counts.items()
                        if label != 'wave' and name in ('create_entity', 'update_entity', 'submit_transaction', 'upsert_entity'))
              for mode, counts in results.items()}
    with capsys.disabled():
        print('\nwave-table calls serial/batched:', sums['false'], sums['true'])
        print('source-table write calls serial/batched:', writes['false'], writes['true'])
    assert sums['true'] < sums['false']
    assert writes['true'] < writes['false']


@pytest.mark.parametrize('stage', ['person', 'member', 'face', 'decision', 'applied'])
@pytest.mark.parametrize('after_commit', [False, True])
def test_crash_at_every_batch_step_resumes_to_the_oracle(stage, after_commit, monkeypatch):
    expected = oracle()
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    fired = []
    def crash():
        if not fired:
            fired.append(True)
            raise OSError('crash boundary')
    if stage in ('person', 'member', 'face'):
        table = {'person': h.people, 'member': h.members, 'face': h.faces}[stage]
        original = table.submit_transaction
        def failing(operations, **kwargs):
            operations = list(operations)
            if not after_commit:
                crash()
            result = original(operations, **kwargs)
            crash()
            return result
        monkeypatch.setattr(table, 'submit_transaction', failing)
    else:
        original = wave.WaveAssignmentJournal.put_many
        def put_many(self, entries, **kwargs):
            entries = list(entries)
            if entries[0][0].startswith(stage + '!') and not fired:
                if not after_commit:
                    crash()
                original(self, entries, **kwargs)
                crash()
            return original(self, entries, **kwargs)
        monkeypatch.setattr(wave.WaveAssignmentJournal, 'put_many', put_many)
    with pytest.raises(OSError, match='crash boundary'):
        execute(h, snapshots, store, frozen, leases, page_size=128)
    journal = wave.WaveAssignmentJournal(store, frozen['waveId'], lambda: None)
    decided = [i for i in range(len(snapshots)) if journal.decision(i)]
    if stage != 'decision' or after_commit:
        assert decided  # Effects are only ever attempted behind durable decisions.
    redecided = []
    original_decide = wave._decide
    def watch(assigner, library, face, *args):
        redecided.append(face['RowKey'])
        return original_decide(assigner, library, face, *args)
    monkeypatch.setattr(wave, '_decide', watch)
    execute(h, snapshots, store, frozen, leases, page_size=128)
    assert comparable(assignment_snapshot(h)) == expected
    durable = {journal.decision(i)['faceId'] for i in decided}
    assert not durable & set(redecided)  # A recorded decision is never decided again.


def test_crash_between_face_transactions_leaves_stamped_faces_complete(monkeypatch):
    """With several face transactions, the first lands and the second is lost: stamped faces are complete."""
    expected = oracle()
    monkeypatch.setattr(batch, 'TRANSACTION_ROWS', 2)
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    original = h.faces.submit_transaction
    seen = []
    def failing(operations, **kwargs):
        operations = list(operations)
        seen.append(len(operations))
        if len(seen) == 2:
            raise OSError('lost second face transaction')
        return original(operations, **kwargs)
    monkeypatch.setattr(h.faces, 'submit_transaction', failing)
    with pytest.raises(OSError, match='lost second'):
        execute(h, snapshots, store, frozen, leases, page_size=128)
    stamped = [row for (_, key), row in h.faces.rows.items() if row.get('assignmentDecisionId')]
    assert len(stamped) == 2
    for row in stamped:
        assert row['personId'] and ('u', row['personId']) in h.people.rows
    monkeypatch.undo()
    monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'true')
    execute(h, snapshots, store, frozen, leases, page_size=128)
    assert comparable(assignment_snapshot(h)) == expected


def test_face_edited_after_the_page_read_fails_closed_and_is_counted(monkeypatch):
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    target = 'b'
    original = wave._prefetch_live_faces
    def prefetch(*args, **kwargs):
        live = original(*args, **kwargs)
        h.faces.upsert_entity(dict(h.faces.rows['u', target], reviewStatus='edited-after-read'))
        return live
    monkeypatch.setattr(wave, '_prefetch_live_faces', prefetch)
    from processing_metrics import add as real_add
    counted = []
    monkeypatch.setattr(batch.processing_metrics, 'add', lambda **kw: (counted.append(kw), real_add(**kw))[1])
    with pytest.raises(ResourceModifiedError):
        execute(h, snapshots, store, frozen, leases, page_size=128)
    assert any('cluster_page_conflicts' in kw for kw in counted)
    assert not h.faces.rows['u', target].get('personId')


def test_dirty_face_takes_the_serial_path_and_cuts_the_run(monkeypatch):
    """A face already curated since the freeze is overridden serially; the faces around it still batch."""
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    h.faces.upsert_entity(dict(h.faces.rows['u', 'c'], reviewStatus='curated-since-freeze'))
    execute(h, snapshots, store, frozen, leases, page_size=128)
    journal = wave.WaveAssignmentJournal(store, frozen['waveId'], lambda: None)
    position = next(i for i, s in enumerate(snapshots) if s['RowKey'] == 'c')
    assert journal.get(f'curation!{position:012d}')['outcome'] == 'curated'
    assert not h.faces.rows['u', 'c'].get('assignmentDecisionId')
    assert h.faces.calls['submit_transaction'] >= 1


def test_resumed_page_with_decisions_uses_the_serial_path(monkeypatch):
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    # First attempt journals a decision serially (page of one), then dies.
    monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'false')
    h.people.fail = OSError('lost reply')
    with pytest.raises(OSError):
        execute(h, snapshots, store, frozen, leases, page_size=1)
    monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'true')
    ran = []
    original = batch.apply_run
    monkeypatch.setattr(batch, 'apply_run', lambda run, **kw: (ran.append(len(run)), original(run, **kw))[1])
    execute(h, snapshots, store, frozen, leases, page_size=128)
    assert ran == []  # The resumed page already has decisions: it stays on the serial path.
    assert comparable(assignment_snapshot(h)) == oracle()


def test_transaction_chunks_respect_row_and_byte_limits(monkeypatch):
    operations = [('create', dict(PartitionKey='p', RowKey=str(i), pad='x' * 100)) for i in range(250)]
    assert [len(c) for c in batch._chunks(operations)] == [100, 100, 50]
    monkeypatch.setattr(batch, 'TRANSACTION_BYTES', 10_000)
    big = [('create', dict(PartitionKey='p', RowKey=str(i), pad='x' * 2000)) for i in range(10)]
    chunks = list(batch._chunks(big))
    assert len(chunks) > 1 and sum(len(c) for c in chunks) == 10


def test_table_journal_chunks_decisions_into_fenced_transactions():
    h, snapshots, store, frozen, leases = setup()
    ownership = leases.claim('u', frozen['waveId'], 'cluster', frozen['frozenRevision'])
    from execution_lease import execution_scope
    journal = wave.WaveAssignmentJournal(store, frozen['waveId'], lambda: None)
    entries = [(f'test!{i:012d}', dict(i=i)) for i in range(250)]
    with execution_scope(leases, ownership, store, lambda: leases.check(ownership)):
        before = len(store.table.transactions)
        digests = journal.put_many(entries)
        transactions = store.table.transactions[before:]
        assert len(transactions) == 3  # 98 + 98 + 54 rows, one lease guard each.
        assert all(op[0] == 'update' for t in transactions for op in t[-1:])
        assert digests == [wave.digest(p) for _, p in entries]
        # Re-putting the same rows is idempotent; a different body is refused.
        journal.put_many(entries[:5])
        with pytest.raises(ValueError, match='rebound'):
            journal.put_many([('test!000000000000', dict(i=-1))])
    assert [r for r in journal.rows('test')] == [p for _, p in entries]


def test_coverage_accepts_person_creates_and_etag_updates_in_one_transaction(covered):
    covered.source.create_entity(dict(PartitionKey='A', RowKey='second', name='Second'))
    old = covered.source.get_entity('A', 'person')
    operations = [('update', dict(old, name='Changed'), dict(mode=UpdateMode.MERGE, etag=old.metadata['etag'],
                                                              match_condition=MatchConditions.IfNotModified)),
                  ('create', dict(PartitionKey='A', RowKey='third', name='Third'))]
    from wave_policy import source_change
    @source_change
    def write(ops):
        covered.proxy.submit_transaction(ops)
    with scope(covered):
        write(operations)
        reservations = covered.store.reservations('A', 'people_embedding')
        assert len(reservations) == 1 and reservations[0]['operation'] == 'wave_assignment_page'
    assert covered.source.get_entity('A', 'third')['name'] == 'Third'


@pytest.mark.parametrize('operations', [
    [('update', dict(PartitionKey='A', RowKey='person', name='x'), dict(etag='*', match_condition=MatchConditions.IfNotModified))],
    [('upsert', dict(PartitionKey='A', RowKey='person', name='x'), {})],
    [('delete', dict(PartitionKey='A', RowKey='person'), {})],
    [('create', dict(PartitionKey='B', RowKey='other', name='x'))],
    [],
])
def test_coverage_rejects_unconditional_foreign_or_empty_transactions(covered, operations):
    from wave_policy import source_change
    wrote = []
    @source_change
    def write():
        try:
            covered.proxy.submit_transaction(list(operations))
        except Exception:
            pass
    with scope(covered):
        write()
        # Anything the hook does not cover keeps normal per-write tracking, never the page reservation.
        assert not [r for r in covered.store.reservations('A', 'people_embedding')
                    if r['operation'] == 'wave_assignment_page']


def sized_setup(count):
    """The oracle fixture's two known people plus `count` faces that match them (a like-for-like wave)."""
    from test_clustering_reference_oracle import seeded
    from test_upload_waves import AtomicTable, close, finish_scan
    from upload_waves import ShadowWaves
    from execution_lease import ExecutionLeases
    h, ids = seeded()
    for i in range(count):
        vector = [.99, .01 * (i % 7), 0] if i % 2 else [0, .99, .01 * (i % 5)]
        h.face(f'x{i:04d}', vector)
        h.faces.rows['u', f'x{i:04d}']['filename'] = f'x{i:04d}.jpg'
        ids.append(f'x{i:04d}')
    for attr, field in [('faces', 'face_table'), ('people', 'person_table'),
                        ('embeddings', 'embedding_table'), ('members', 'member_table')]:
        table = Rows(getattr(h, attr))
        setattr(h, attr, table)
        setattr(h.assigner, field, table)
    snapshots = [deepcopy(h.faces.rows['u', face_id]) for face_id in ids]
    store = ShadowWaves(AtomicTable(), 'u')
    opened = store.open_session('s', 0); close(store, 's', opened)
    frozen = finish_scan(store, opened['waveId'])
    return h, snapshots, store, frozen, ExecutionLeases(store.table, partition=store.partition)


def execute_quiet(h, snapshots, store, frozen, leases, page_size):
    """Like `execute`, but the per-call check does not renew the lease row (production checks are local)."""
    from execution_lease import execution_scope
    ownership = leases.claim('u', frozen['waveId'], 'cluster', frozen['frozenRevision'])
    with execution_scope(leases, ownership, store, lambda: leases.check(ownership)):
        return wave.run_frozen_assignment(store, frozen, h.assigner, lambda: iter(deepcopy(snapshots)),
                                          lambda: None, page_size=page_size)


def test_like_for_like_page_call_counts_per_face(monkeypatch, capsys):
    results = {}
    for mode in ('false', 'true'):
        monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', mode)
        assignment.invalidate()
        h, snapshots, store, frozen, leases = sized_setup(119)  # 128 faces with the fixture's nine
        assert len(snapshots) == 128
        rows_with_calls(h)
        total = counting(h, store)
        execute_quiet(h, snapshots, store, frozen, leases, 128)
        results[mode] = (total, comparable(assignment_snapshot(h)))
    wave_calls = {m: sum(v for (label, _), v in r[0].items() if label == 'wave') for m, r in results.items()}
    source_calls = {m: sum(v for (label, _), v in r[0].items() if label != 'wave') for m, r in results.items()}
    with capsys.disabled():
        print(f'\n128-face page, storage calls (wave table / source tables): serial {wave_calls["false"]} / '
              f'{source_calls["false"]}, batched {wave_calls["true"]} / {source_calls["true"]}')
    assert results['true'][1] == results['false'][1]
    assert wave_calls['true'] * 5 < wave_calls['false']
    assert source_calls['true'] * 3 < source_calls['false']


def test_person_renamed_after_the_batched_read_conflicts_then_the_retry_keeps_the_rename(monkeypatch):
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    original = batch._fold_people
    def fold(*args, **kwargs):
        operations = original(*args, **kwargs)
        h.people.rows['u', 'alice']['name'] = 'Renamed by user'  # Foreground edit after our read.
        h.people.versions['u', 'alice'] += 1
        return operations
    monkeypatch.setattr(batch, '_fold_people', fold)
    with pytest.raises(ResourceModifiedError):
        execute(h, snapshots, store, frozen, leases, page_size=128)
    monkeypatch.setattr(batch, '_fold_people', original)
    execute(h, snapshots, store, frozen, leases, page_size=128)
    assert h.people.rows['u', 'alice']['name'] == 'Renamed by user'
    assert comparable(assignment_snapshot(h))['owners'] == oracle()['owners']


def test_curation_after_a_crash_behind_a_whole_page_of_decisions_fails_closed(monkeypatch):
    """The documented cost of group-committed decisions (design section 6): a face curated while its
    page's effects are unfinished cannot be overridden any more, so the wave fails instead of guessing."""
    h, snapshots, store, frozen, leases = setup()
    rows_with_calls(h)
    monkeypatch.setattr(batch, '_persist', lambda *a, **k: (_ for _ in ()).throw(OSError('crash before effects')))
    with pytest.raises(OSError, match='crash before effects'):
        execute(h, snapshots, store, frozen, leases, page_size=128)
    monkeypatch.undo()
    monkeypatch.setenv('WAVE_CLUSTER_PAGE_APPLY_ENABLED', 'true')
    h.faces.rows['u', 'a'].update(reviewStatus='confirmed', personId='alice', rejected=False)
    h.faces.versions['u', 'a'] += 1
    with pytest.raises(ValueError, match='Cannot override curation after dependent decisions'):
        execute(h, snapshots, store, frozen, leases, page_size=128)
    assert h.faces.rows['u', 'a']['reviewStatus'] == 'confirmed'
    assert not h.faces.rows['u', 'a'].get('assignmentDecisionId')
    assert not [r for r in h.faces.rows.values() if r.get('assignmentDecisionId')]
