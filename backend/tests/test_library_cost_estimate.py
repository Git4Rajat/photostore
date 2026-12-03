"""Per-library monthly cost estimate: pricing rules and who may see it."""
from datetime import datetime, timezone

import pytest

import app
import cost_estimate
import password_auth
from fakes import make_store

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
GB = 1_000_000_000


def test_prices_storage_for_everything_kept_and_upload_processing_for_this_month():
    rows = [
        {'size': 3 * GB, 'uploadedAt': '2026-12-01T10:00:00Z'},
        {'size': GB, 'uploadedAt': '2026-11-30T23:59:59Z'},
        {'size': GB},                                                    # uploaded before uploads were dated
        {'size': GB, 'processing_state': 'trashed', 'uploadedAt': '2026-12-02T00:00:00Z'},   # trash still takes space
        {'size': 9 * GB, 'processing_state': 'deleted'},                   # already gone
    ]
    result = cost_estimate.estimate(rows, now=NOW)
    assert result['month'] == '2026-12' and result['currency'] == 'SEK'
    assert result['storage']['photos'] == 4 and result['storage']['originalBytes'] == 6 * GB
    billed = 6 * GB + 4 * cost_estimate.DERIVATIVE_BYTES_PER_PHOTO
    assert result['storage']['cost'] == round(billed / GB * cost_estimate.STORAGE_SEK_PER_GB_MONTH, 2)
    assert result['upload'] == {'photos': 2, 'bytes': 4 * GB, 'cost': round(2 * cost_estimate.UPLOAD_SEK_PER_PHOTO, 2)}
    assert result['total'] == round(result['storage']['cost'] + result['upload']['cost'] + result['processing']['cost'], 2)


def test_empty_library_costs_nothing():
    assert cost_estimate.estimate([], now=NOW)['total'] == 0


@pytest.fixture
def costs(monkeypatch):
    store = make_store()
    for user in (password_auth.OWNER_USER_ID, 'bob', 'carol'):
        store.create_user(email=f'{user}@example.com', user_id=user, password_hash='unused')
        store.ensure_personal_library(user)
    store.add_membership('carol', 'bob')
    monkeypatch.setattr(app, 'library_store', store)
    monkeypatch.setattr(app, 'SESSION_SECRET', 'cost-test-secret-with-at-least-32-bytes')
    monkeypatch.setattr(app, 'AUTH_MODE', 'password')
    monkeypatch.setattr(app, 'ADMIN_USER_IDS', set())
    monkeypatch.setattr(app, '_suspension_cache', {})
    monkeypatch.setattr(app, '_cost_estimate_cache', {})
    scans = []
    monkeypatch.setattr(app, '_library_cost_rows', lambda library: scans.append(library) or [{'size': 2 * GB, 'uploadedAt': cost_estimate.now_iso()}])
    return app.app.test_client(), scans


def headers(user, library=None):
    return {'Authorization': f'Bearer {app._issue_session_for(user, library_id=library or user)}'}


def test_owner_sees_their_library_estimate_and_it_is_cached(costs):
    client, scans = costs
    first = client.get('/api/library/cost', headers=headers('bob'))
    assert first.status_code == 200
    assert first.get_json()['upload']['photos'] == 1 and first.get_json()['total'] > 0
    client.get('/api/library/cost', headers=headers('bob'))
    assert scans == ['bob']


def test_members_and_strangers_cannot_see_it_but_the_admin_can(costs):
    client, _scans = costs
    assert client.get('/api/library/cost', headers=headers('carol', 'bob')).status_code == 403
    assert client.get('/api/library/all/bob/cost', headers=headers('carol')).status_code == 403
    admin = headers(password_auth.OWNER_USER_ID)
    assert client.get('/api/library/all/bob/cost', headers=admin).status_code == 200
    assert client.get('/api/library/all/nope/cost', headers=admin).status_code == 404


def test_estimate_failure_is_retryable_not_zero(costs, monkeypatch):
    client, _scans = costs
    monkeypatch.setattr(app, '_library_cost_rows', lambda library: (_ for _ in ()).throw(RuntimeError('table down')))
    assert client.get('/api/library/cost', headers=headers('bob')).status_code == 503
