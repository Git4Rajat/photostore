"""Polling reads re-request the same maintenance intent; only one per window reaches storage."""
import app


def test_read_requests_are_throttled_but_changes_are_not(monkeypatch):
    calls = []
    monkeypatch.setattr(app, '_enqueue_index_build', lambda *a, **k: calls.append((a, k)) or 'queued')
    assert app.enqueue_index_build('u', 'no-access-index', 'access') == 'queued'
    assert app.enqueue_index_build('u', 'no-access-index', 'access') == 'already_active'
    assert len(calls) == 1
    app.enqueue_index_build('u', 'no-access-index', 'sort')       # other scope
    app.enqueue_index_build('v', 'no-access-index', 'access')     # other library
    assert len(calls) == 3
    for _ in range(3):                                            # a real edit is never throttled
        app.enqueue_index_build('u', 'metadata-change', 'search')
    assert len(calls) == 6


def test_unavailable_is_not_remembered(monkeypatch):
    results = iter(['unavailable', 'queued'])
    monkeypatch.setattr(app, '_enqueue_index_build', lambda *a, **k: next(results))
    assert app.enqueue_index_build('u', 'trigger', 'search') == 'unavailable'
    assert app.enqueue_index_build('u', 'trigger', 'search') == 'queued'
