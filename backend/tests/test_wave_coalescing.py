"""A chain of selections joins one wave while Vision has not started, within explicit caps."""
import pytest

from index_work import WorkStore
from upload_wave_execution import dispatch_outbox, stage_work_store
from upload_waves import ShadowWaves
from tests.test_upload_waves import close, register_accepted
from tests.test_wave_recovery import RuntimeTable


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv('WAVE_COALESCE_HOLD_SECONDS', '90')
    monkeypatch.setenv('WAVE_COALESCE_MAX_FILES', '4000')
    monkeypatch.setenv('WAVE_COALESCE_MAX_SECONDS', '900')
    table = RuntimeTable()
    now = [1000.0]
    store = ShadowWaves(table, 'library-A', clock=lambda: now[0])
    table.create_entity(store._row('policy', protocol='library-wave-v1', cleanupState=''))
    return store, now


def chunk(store, name):
    wave, row = register_accepted(store, name, photo='p-' + name, revision='r-' + name, item='i-' + name)
    return wave, close(store, name, row)


def test_next_selection_within_the_hold_joins_the_closed_wave(world):
    store, now = world
    first, _ = chunk(store, 'a')
    closed = store._required(store.wave_key(first))
    assert closed['state'] == 'processing_pending' and closed['releaseAfter'] == now[0] + 90
    assert store._required('control')['collectingWaveId'] == first
    now[0] += 60
    second, _ = chunk(store, 'b')
    assert second == first
    wave = store._required(store.wave_key(first))
    assert wave['sessionCount'] == 2 and wave['memberCount'] == 2
    assert wave['visionPendingKey'].endswith('!2') and wave['releaseAfter'] == now[0] + 90


def test_joining_after_the_hold_still_works_until_vision_claims_the_wave(world):
    store, now = world
    first, _ = chunk(store, 'a')
    now[0] += 400
    assert chunk(store, 'b')[0] == first


def test_vision_claim_seals_the_wave_for_a_successor(world):
    store, now = world
    first, _ = chunk(store, 'a')
    store.evaluate(first)  # Vision's first pass leaves processing_pending
    assert store._required(store.wave_key(first))['state'] == 'processing'
    second, _ = chunk(store, 'b')
    assert second != first
    assert store._required(store.wave_key(second))['predecessorWaveId'] == first


def test_age_cap_stops_new_selections_joining_a_long_chain(world):
    store, now = world
    first, _ = chunk(store, 'a')
    now[0] += 600
    assert chunk(store, 'b')[0] == first  # inside the 900 s cap
    now[0] += 400  # 1000 s since the first close
    assert chunk(store, 'c')[0] != first
    assert store._required(store.wave_key(first))['memberCount'] == 2


def test_close_past_the_age_cap_seals_the_wave_immediately(world):
    store, now = world
    first, _ = chunk(store, 'a')
    wave, row = register_accepted(store, 'b', photo='p-b', revision='r-b', item='i-b')
    now[0] += 1000  # the chunk itself took longer than the cap
    close(store, 'b', row)
    assert wave == first
    assert store._required('control')['collectingWaveId'] == ''
    assert store._required(store.wave_key(first))['releaseAfter'] == 0


def test_size_cap_seals_the_chain(world, monkeypatch):
    store, now = world
    monkeypatch.setenv('WAVE_COALESCE_MAX_FILES', '2')
    first, _ = chunk(store, 'a')
    assert chunk(store, 'b')[0] == first
    assert store._required('control')['collectingWaveId'] == ''
    assert chunk(store, 'c')[0] != first


def test_overlapping_sessions_join_even_past_the_age_cap(world):
    store, now = world
    wave, _ = chunk(store, 'a')
    assert store.open_session('b', 1)['waveId'] == wave  # joins inside the hold, stays open
    now[0] += 5000
    assert store.open_session('c', 1)['waveId'] == wave


def test_zero_hold_restores_one_wave_per_closed_intake(world, monkeypatch):
    store, now = world
    monkeypatch.setenv('WAVE_COALESCE_HOLD_SECONDS', '0')
    first, _ = chunk(store, 'a')
    assert store._required('control')['collectingWaveId'] == ''
    assert chunk(store, 'b')[0] != first


def test_vision_release_waits_out_the_hold_and_a_reclose_supersedes_it(world, monkeypatch):
    monkeypatch.setenv('UPLOAD_WAVE_EXECUTION_ENABLED', 'true')
    store, now = world
    work = stage_work_store(RuntimeTable(), clock=lambda: now[0])
    first, _ = chunk(store, 'a')
    key = store._required(store.wave_key(first))['visionPendingKey']
    assert dispatch_outbox(work, store, store.library, key, 'vision')
    from upload_waves import digest
    row = work._get(work.key(store.library, f'wave-vision:{first}:{digest(key)}'))
    assert row['notBefore'] == now[0] + 90
    now[0] += 30
    chunk(store, 'b')
    assert not store.outbox_eligible(store._required(store.wave_key(first)), store._get(key))
