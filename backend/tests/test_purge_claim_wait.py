"""A purge chunk waits for the library cleanup claim instead of failing the whole job."""
from __future__ import annotations

import pytest

import app
import processing_cleanup
from upload_waves import Conflict


@pytest.fixture
def clock(monkeypatch):
    now = {'t': 1000.0}
    monkeypatch.setattr(app.time, 'monotonic', lambda: now['t'])
    monkeypatch.setattr(app.time, 'sleep', lambda s: now.__setitem__('t', now['t'] + s))
    return now


def _fence(monkeypatch, failures, message='Library cleanup is already claimed'):
    calls = []

    def fake(table, metadata, user, names):
        calls.append(list(names))
        if len(calls) <= failures:
            raise Conflict(message)
    monkeypatch.setattr(processing_cleanup, 'fence_photo_deletion', fake)
    return calls


def test_waits_for_a_held_claim_then_fences(clock, monkeypatch):
    calls = _fence(monkeypatch, failures=4)
    app._fence_photo_deletion_waiting('u1', ['a.jpg'], 660)
    assert len(calls) == 5


def test_gives_up_when_the_claim_outlasts_the_wait(clock, monkeypatch):
    calls = _fence(monkeypatch, failures=10_000)
    with pytest.raises(Conflict, match='already claimed'):
        app._fence_photo_deletion_waiting('u1', ['a.jpg'], 30)
    assert 2 <= len(calls) < 30
    assert clock['t'] - 1000.0 <= 30


def test_no_wait_means_one_attempt(clock, monkeypatch):
    calls = _fence(monkeypatch, failures=1)
    with pytest.raises(Conflict):
        app._fence_photo_deletion_waiting('u1', ['a.jpg'], 0)
    assert len(calls) == 1


def test_other_conflicts_are_not_retried(clock, monkeypatch):
    calls = _fence(monkeypatch, failures=1, message='Deletion preparation lease expired; retry')
    with pytest.raises(Conflict):
        app._fence_photo_deletion_waiting('u1', ['a.jpg'], 660)
    assert len(calls) == 1


def test_job_waits_long_inline_waits_short(monkeypatch):
    waits = []
    monkeypatch.setattr(app, '_attached_live_clips', lambda uid, names: [])
    monkeypatch.setattr(app, '_hard_delete_photos_chunk',
                        lambda uid, chunk, claim_wait=0.0: waits.append(claim_wait) or (list(chunk), [], set()))
    app._hard_delete_photos_now('u1', ['a.jpg'])
    app._hard_delete_photos_now('u1', ['a.jpg'], progress=lambda done, total: None)
    assert waits == [app.PURGE_INLINE_CLAIM_WAIT_SECONDS, app.PURGE_JOB_CLAIM_WAIT_SECONDS]
    assert app.PURGE_JOB_CLAIM_WAIT_SECONDS > 600 > app.PURGE_INLINE_CLAIM_WAIT_SECONDS
