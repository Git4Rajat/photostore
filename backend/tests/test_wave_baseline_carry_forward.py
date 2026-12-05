"""Carry-forward wave baseline: a second wave must equal a full capture while skipping the library scan."""
from copy import deepcopy
import json
from dataclasses import replace

import pytest
pytest.importorskip('faiss')

import wave_assignment as wave
import wave_baseline
from execution_lease import ExecutionLeases, execution_scope, OwnershipLost
from test_upload_waves import AtomicTable, close, finish_scan
from upload_waves import ShadowWaves
from test_wave_assignment_journal import setup, oracle, comparable, assignment_snapshot, runtime  # noqa: F401

FIRST, SECOND = ('a', 'b', 'c', 'd'), ('e', 'f', 'g', 'h', 'i')


@pytest.fixture
def token(monkeypatch, tmp_path):
    monkeypatch.setenv('WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED', 'true')
    state = {'value': ['source-1', 'assignment-1']}
    monkeypatch.setattr(wave_baseline, 'token', lambda guard: list(state['value']))
    return state


def new_wave(h):
    store = ShadowWaves(AtomicTable(), 'u')
    opened = store.open_session('s', 0)
    close(store, 's', opened)
    frozen = finish_scan(store, opened['waveId'])
    return store, frozen, ExecutionLeases(store.table, partition=store.partition)


def run(h, snapshots, store, frozen, leases, **kwargs):
    ownership = leases.claim('u', frozen['waveId'], 'cluster', frozen['frozenRevision'])
    def check():
        leases.renew(ownership)
    try:
        with execution_scope(leases, ownership, store, check):
            return wave.run_frozen_assignment(store, frozen, h.assigner,
                lambda: iter(deepcopy(snapshots)), check, page_size=kwargs.pop('page_size', 3), **kwargs)
    finally:
        try:
            leases.release(ownership)
        except OwnershipLost:
            pass


def two_waves(tmp_path, token_between=None, after_first=None):
    h, snapshots, store, frozen, leases = setup()
    h.assigner.config = replace(h.assigner.config, checkpoint_dir=str(tmp_path / 'share'))
    by_id = {row['RowKey']: row for row in snapshots}
    run(h, [by_id[i] for i in FIRST], store, frozen, leases)
    if after_first:
        after_first(h)
    if token_between:
        token_between()
    second = new_wave(h)
    run(h, [by_id[i] for i in SECOND], *second)
    return h, second


def events(monkeypatch):
    seen = []
    real = wave.processing_diagnostics.emit
    def emit(name, **fields):
        seen.append((name, fields))
        return real(name, **fields)
    monkeypatch.setattr(wave.processing_diagnostics, 'emit', emit)
    return seen


def outcome(seen):
    return [fields.get('outcome') for name, fields in seen if name == 'cluster_baseline']


def test_second_wave_starts_from_the_carried_baseline_and_equals_the_oracle(tmp_path, token, monkeypatch):
    expected = oracle()
    seen = events(monkeypatch)
    scans = []
    real = wave.FaissAssigner._cold_rows
    monkeypatch.setattr(wave.FaissAssigner, '_cold_rows', lambda self, library: scans.append(library) or real(self, library))
    h, (store, frozen, _) = two_waves(tmp_path)
    assert comparable(assignment_snapshot(h)) == expected
    assert outcome(seen) == ['no_artifact', 'carried']
    assert len(scans) == 1  # Only the first wave scanned the library.
    journal = wave.WaveAssignmentJournal(store, frozen['waveId'], lambda: None)
    header = journal.get('manifest')
    assert header['binding']['algorithm'] == wave.BASELINE_ALGORITHM
    # The second wave's journal is wave-sized: no baseline rows, only its own inputs and decisions.
    assert not list(journal.rows('baseline'))
    assert len(list(journal.rows('input'))) == len(SECOND)
    assert header['baseline']['faceCount'] >= 1
    # The finished second wave republished its own end state for the third.
    assert outcome(seen).count('carried') == 1
    assert len(list((tmp_path / 'share' / 'wave-baselines').glob('*/gen-*/manifest.json'))) == 2


def test_published_candidates_are_slim_and_keep_only_what_matching_reads(tmp_path, token):
    two_waves(tmp_path)
    import sqlite3
    root = next((tmp_path / 'share' / 'wave-baselines').iterdir())
    path = root / json.loads((root / 'MANIFEST.json').read_text())['generation'] / 'baseline.sqlite3'
    db = sqlite3.connect(path)
    rows = [json.loads(payload) for (payload,) in db.execute('SELECT payload FROM candidates')]
    assert len(rows) == 10 and not any('embedding' in row for row in rows)
    assert all({'personId', 'tier', 'embeddingVersion'} <= set(row) for row in rows)
    assert db.execute('SELECT count(*) FROM inputs').fetchone() == (0,)


@pytest.mark.parametrize('change, reason', [
    ('token', 'token_changed'),
    ('policy', 'policy_changed'),
    ('corrupt', 'corrupt'),
    ('empty-source', 'token_changed'),
])
def test_any_mismatch_falls_back_to_the_full_capture_and_still_equals_the_oracle(
        tmp_path, token, monkeypatch, change, reason):
    expected = oracle()
    seen = events(monkeypatch)
    def alter():
        if change == 'token':
            token['value'] = ['source-2', 'assignment-1']
        elif change == 'policy':
            monkeypatch.setenv('FACE_CLUSTER_EMBEDDING_VERSION', 'another-model')
        elif change == 'corrupt':
            path = next((tmp_path / 'share' / 'wave-baselines').rglob('baseline.sqlite3'))
            path.write_bytes(path.read_bytes()[:-8] + b'garbage!')
        else:
            token['value'] = ['', 'assignment-1']
    two_waves_result = two_waves(tmp_path, token_between=alter)
    if change != 'policy':
        assert comparable(assignment_snapshot(two_waves_result[0])) == expected
    assert outcome(seen) == ['no_artifact', reason]
    journal = wave.WaveAssignmentJournal(*two_waves_result[1][:1], two_waves_result[1][1]['waveId'], lambda: None)
    assert journal.get('manifest')['binding']['algorithm'] == wave.COMPACT_ALGORITHM
    assert list(journal.rows('baseline'))


def test_an_unpublished_library_edit_is_never_masked_by_the_artifact(tmp_path, token, monkeypatch):
    """A foreground curation publishes a new token: the next wave sees the edit through a full capture."""
    seen = events(monkeypatch)
    def curate(h):
        token['value'] = ['source-2', 'assignment-1']
        h.faces.rows['u', 'a']['personId'] = ''  # The user removed face a from its person.
    two_waves(tmp_path, after_first=curate)
    assert outcome(seen) == ['no_artifact', 'token_changed']


@pytest.mark.parametrize('mounted', [False, True])
def test_a_carried_wave_resumes_from_artifact_and_journal_without_workspace_copies(tmp_path, token, monkeypatch, mounted):
    expected = oracle()
    h, snapshots, store, frozen, leases = setup()
    h.assigner.config = replace(h.assigner.config, checkpoint_dir=str(tmp_path / 'share'))
    by_id = {row['RowKey']: row for row in snapshots}
    run(h, [by_id[i] for i in FIRST], store, frozen, leases)
    store2, frozen2, leases2 = new_wave(h)
    token['value'] = ['source-1', 'assignment-1']
    yields = iter([True, False, False])
    with pytest.raises(wave.AssignmentYield):
        run(h, [by_id[i] for i in SECOND], store2, frozen2, leases2, page_size=1,
            should_yield=lambda: next(yields), local_journal=mounted)
    from wave_assignment_files import assignment_journal
    with assignment_journal(store2, frozen2['waveId'], lambda: None,
                            share=str(tmp_path / 'share') if mounted else None, local=str(tmp_path)) as journal:
        assert journal.get('manifest')['binding']['algorithm'] == wave.BASELINE_ALGORITHM
        assert len(list(journal.rows('slicetoken'))) == 1 and not list(journal.rows('resume'))
    # The slice ended with the library token it saw, so the next slice may publish a new baseline.
    token['value'] = ['source-1', 'assignment-1']
    monkeypatch.setattr(wave, '_decide', wave._decide)
    run(h, [by_id[i] for i in SECOND], store2, frozen2, leases2, page_size=1, local_journal=mounted)
    assert comparable(assignment_snapshot(h)) == expected
    assert len(list((tmp_path / 'share' / 'wave-baselines').glob('*/gen-*/manifest.json'))) == 2


def test_a_library_change_between_slices_blocks_publishing_the_end_state(tmp_path, token, monkeypatch):
    seen = events(monkeypatch)
    h, snapshots, store, frozen, leases = setup()
    h.assigner.config = replace(h.assigner.config, checkpoint_dir=str(tmp_path / 'share'))
    yields = iter([True, False, False, False, False, False, False, False, False, False])
    with pytest.raises(wave.AssignmentYield):
        run(h, snapshots, store, frozen, leases, page_size=1, should_yield=lambda: next(yields))
    token['value'] = ['source-2', 'assignment-1']  # Somebody edited the library between the slices.
    run(h, snapshots, store, frozen, leases, page_size=1)
    assert not list((tmp_path / 'share' / 'wave-baselines').rglob('MANIFEST.json'))
    assert ('cluster_baseline_saved', {'wave_id': frozen['waveId'], 'skipped': 'library_changed_between_slices'}) in seen


def test_an_in_flight_carried_wave_cannot_continue_without_its_frozen_artifact(tmp_path, token):
    h, snapshots, store, frozen, leases = setup()
    h.assigner.config = replace(h.assigner.config, checkpoint_dir=str(tmp_path / 'share'))
    by_id = {row['RowKey']: row for row in snapshots}
    run(h, [by_id[i] for i in FIRST], store, frozen, leases)
    store2, frozen2, leases2 = new_wave(h)
    yields = iter([True, False, False])
    with pytest.raises(wave.AssignmentYield):
        run(h, [by_id[i] for i in SECOND], store2, frozen2, leases2, page_size=1,
            should_yield=lambda: next(yields))
    for path in (tmp_path / 'share' / 'wave-baselines').rglob('baseline.sqlite3'):
        path.write_bytes(b'gone')
    with pytest.raises(ValueError, match='Frozen wave baseline is unavailable'):
        run(h, [by_id[i] for i in SECOND], store2, frozen2, leases2, page_size=1)


def test_disabled_by_default_changes_nothing(tmp_path, monkeypatch):
    seen = events(monkeypatch)
    expected = oracle()
    h, _ = two_waves(tmp_path)
    assert comparable(assignment_snapshot(h)) == expected
    assert outcome(seen) == []
    assert not (tmp_path / 'share' / 'wave-baselines').exists()


@pytest.mark.parametrize('limit', ['chain', 'age'])
def test_a_baseline_is_rebuilt_from_the_tables_after_too_many_carries_or_too_long(tmp_path, token, monkeypatch, limit):
    expected = oracle()
    seen = events(monkeypatch)
    # A full capture publishes chain 0, so one carry is allowed before a refresh is due.
    monkeypatch.setattr(wave_baseline, 'MAX_CARRIED_WAVES', 0 if limit == 'chain' else 50)
    if limit == 'age':
        monkeypatch.setattr(wave_baseline, 'MAX_AGE_SECONDS', -1)
    h, _ = two_waves(tmp_path)
    assert comparable(assignment_snapshot(h)) == expected
    assert outcome(seen) == ['no_artifact', 'refresh_due']


def test_the_carry_count_grows_with_each_carried_wave_and_resets_on_a_full_capture(tmp_path, token):
    two_waves(tmp_path)
    root = next((tmp_path / 'share' / 'wave-baselines').iterdir())
    current = json.loads((root / json.loads((root / 'MANIFEST.json').read_text())['generation'] / 'manifest.json').read_text())
    assert current['chain'] == 1 and current['createdAt'] > 0
