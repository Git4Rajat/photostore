"""Shadow comparison of a carry-forward wave baseline: diagnostic only, never changes a wave."""
import pytest
pytest.importorskip('faiss')

import wave_assignment as wave
import wave_baseline_shadow as shadow
from test_wave_assignment_journal import setup, execute, oracle, comparable, assignment_snapshot, runtime  # noqa: F401


def workspace_with(candidates, people):
    workspace = wave.Workspace(':memory:')
    for face, person in candidates.items():
        workspace.put('candidates', face, dict(faceId=face, personId=person, tier='t', embeddingVersion='v',
                                               embedding=[0.5, 0.25], extra='ignored'))
    for person, faces in people.items():
        workspace.put('people', person, dict(RowKey=person, faceIds=faces, repEmbedding='[1]',
                                             repEmbeddingTier='t', embeddingVersion='v', updatedAt='ignored'))
    return workspace


def test_record_round_trips_and_matches_an_identical_capture(tmp_path):
    first = workspace_with({'f1': 'p1', 'f2': 'p1'}, {'p1': '["f1","f2"]'})
    prints = shadow.fingerprint(first)
    shadow.save(tmp_path, 'lib', ['s', 'a'], 'wave-1', prints)
    # Bookkeeping fields do not participate; an identical capture matches.
    second = workspace_with({'f1': 'p1', 'f2': 'p1'}, {'p1': '["f1","f2"]'})
    outcome, counts = shadow.compare(shadow.load(tmp_path, 'lib'), ['s', 'a'], shadow.fingerprint(second))
    assert (outcome, any(counts.values())) == ('match', False)


@pytest.mark.parametrize('candidates, people, expected', [
    ({'f1': 'p1', 'f2': 'p1', 'f3': 'p1'}, {'p1': '["f1","f2"]'}, {'candidates_only_captured': 1}),
    ({'f1': 'p1'}, {'p1': '["f1","f2"]'}, {'candidates_only_recorded': 1}),
    ({'f1': 'p1', 'f2': 'p2'}, {'p1': '["f1","f2"]', 'p2': '[]'},
     {'candidates_differing': 1, 'people_only_captured': 1}),
    ({'f1': 'p1', 'f2': 'p1'}, {'p1': '["f1"]'}, {'people_differing': 1}),
])
def test_any_baseline_difference_is_a_mismatch_with_counts(tmp_path, candidates, people, expected):
    shadow.save(tmp_path, 'lib', ['s', 'a'], 'wave-1', shadow.fingerprint(
        workspace_with({'f1': 'p1', 'f2': 'p1'}, {'p1': '["f1","f2"]'})))
    outcome, counts = shadow.compare(shadow.load(tmp_path, 'lib'), ['s', 'a'],
                                     shadow.fingerprint(workspace_with(candidates, people)))
    assert outcome == 'mismatch'
    assert {k: v for k, v in counts.items() if v} == expected


def test_changed_token_or_missing_record_skips_the_comparison(tmp_path):
    prints = shadow.fingerprint(workspace_with({'f1': 'p1'}, {'p1': '[]'}))
    assert shadow.compare(None, ['s', 'a'], prints) == ('no_record', {})
    shadow.save(tmp_path, 'lib', ['s', 'a'], 'wave-1', prints)
    record = shadow.load(tmp_path, 'lib')
    assert shadow.compare(record, ['s', 'b'], prints) == ('token_changed', {})
    assert shadow.compare(record, None, prints) == ('token_changed', {})
    assert shadow.load(tmp_path, 'other-library') is None


def test_disabled_by_default_and_never_raises(tmp_path, monkeypatch):
    workspace = workspace_with({'f1': 'p1'}, {'p1': '[]'})
    class Guard:
        checkpoint_revision = ('s', 'a')
    class Config:
        checkpoint_dir = str(tmp_path)
    shadow.record_end_state(Config, 'lib', 'w', Guard, workspace)
    assert not list(tmp_path.rglob('*.gz'))
    monkeypatch.setenv('WAVE_CLUSTER_BASELINE_SHADOW_ENABLED', 'true')
    shadow.record_end_state(Config, 'lib', 'w', Guard, workspace)
    assert len(list(tmp_path.rglob('*.json.gz'))) == 1
    # A corrupt record or unwritable root is reported, not raised.
    next(tmp_path.rglob('*.json.gz')).write_bytes(b'not gzip')
    shadow.check_capture(Config, 'lib', 'w', Guard, workspace)
    Config.checkpoint_dir = str(tmp_path / 'file')
    (tmp_path / 'file').write_text('x')
    shadow.record_end_state(Config, 'lib', 'w', Guard, workspace)


def test_shadow_run_records_the_end_state_without_changing_assignments(tmp_path, monkeypatch):
    monkeypatch.setenv('WAVE_CLUSTER_BASELINE_SHADOW_ENABLED', 'true')
    monkeypatch.setattr(shadow, 'directory', lambda config: tmp_path)
    monkeypatch.setattr(shadow, '_token', lambda guard: ['source', 'assignment'])
    expected = oracle()
    h, snapshots, store, frozen, leases = setup()
    execute(h, snapshots, store, frozen, leases, page_size=3)
    assert comparable(assignment_snapshot(h)) == expected
    record = shadow.load(tmp_path, store.library)
    assert record['token'] == ['source', 'assignment'] and record['waveId'] == frozen['waveId']
    assert len(record['candidates']) >= len(snapshots) and record['people']
    # The assumption the carry-forward design rests on: a fresh full capture of the library as the
    # wave left it fingerprints identically to the wave's own end-state workspace.
    capture = wave.Workspace(':memory:')
    try:
        for row in h.assigner._cold_rows(store.library):
            capture.put('candidates', row['faceId'], dict(row, embedding=row['embedding'].tolist()))
        person_ids = {row['personId'] for row in capture.rows('candidates')}
        for person_id, person in wave.read_entities(h.assigner.person_table, store.library, person_ids).items():
            if person is not None:
                capture.put('people', person_id, wave.clean(person))
        outcome, counts = shadow.compare(record, ['source', 'assignment'], shadow.fingerprint(capture))
    finally:
        capture.close()
    assert (outcome, {k: v for k, v in counts.items() if v}) == ('match', {})
