"""Platform admin: the OWNER_EMAIL account sees every library and its owner."""
import pytest

import app
import password_auth
from fakes import make_store


@pytest.fixture
def platform(monkeypatch):
    store = make_store()
    owner = password_auth.OWNER_USER_ID
    for user in (owner, 'bob', 'carol'):
        store.create_user(email=f'{user}@example.com', user_id=user, password_hash='unused')
        store.ensure_personal_library(user)
    store.rename_library('bob', 'Bob family')
    store.add_membership('carol', 'bob')
    monkeypatch.setattr(app, 'library_store', store)
    monkeypatch.setattr(app, 'SESSION_SECRET', 'platform-test-secret-with-at-least-32-bytes')
    monkeypatch.setattr(app, 'AUTH_MODE', 'password')
    monkeypatch.setattr(app, 'ADMIN_USER_IDS', set())
    return store, app.app.test_client()


def headers(user):
    return {'Authorization': f'Bearer {app._issue_session_for(user, library_id=user)}'}


def test_owner_account_lists_every_library_with_owner_and_members(platform):
    _store, client = platform
    response = client.get('/api/library/all', headers=headers(password_auth.OWNER_USER_ID))
    assert response.status_code == 200
    libraries = {lib['libraryId']: lib for lib in response.get_json()['libraries']}
    assert set(libraries) == {password_auth.OWNER_USER_ID, 'bob', 'carol'}
    bob = libraries['bob']
    assert bob['name'] == 'Bob family'
    assert bob['ownerEmail'] == 'bob@example.com'
    assert [(m['email'], m['isOwner']) for m in bob['members']] == [('bob@example.com', True), ('carol@example.com', False)]


def test_other_accounts_are_refused_and_not_flagged_admin(platform):
    _store, client = platform
    assert client.get('/api/library/all', headers=headers('bob')).status_code == 403
    assert client.get('/api/library/all').status_code == 401
    assert client.get('/api/library/mine', headers=headers('bob')).get_json()['isPlatformAdmin'] is False
    mine = client.get('/api/library/mine', headers=headers(password_auth.OWNER_USER_ID)).get_json()
    assert mine['isPlatformAdmin'] is True


def test_entra_mode_matches_the_owner_email(platform, monkeypatch):
    monkeypatch.setattr(app, 'AUTH_MODE', 'entra')
    monkeypatch.setattr(app, 'OWNER_EMAIL', 'Carol@Example.com')
    assert app._resolve_user_role('carol') == 'admin'
    assert app._resolve_user_role('bob') == ''
    monkeypatch.setattr(app, 'OWNER_EMAIL', '')
    assert app._resolve_user_role('carol') == ''


def test_storage_failure_is_a_retryable_error_not_an_empty_list(platform, monkeypatch):
    store, client = platform
    monkeypatch.setattr(store, 'platform_overview', lambda: (_ for _ in ()).throw(RuntimeError('table down')))
    response = client.get('/api/library/all', headers=headers(password_auth.OWNER_USER_ID))
    assert response.status_code == 503


# -- Stop / Resume ---------------------------------------------------------------

import importlib


@pytest.fixture
def stoppable(platform, monkeypatch):
    store, client = platform
    monkeypatch.setattr(app, '_suspension_cache', {})
    synced = []
    monkeypatch.setattr(app, '_sync_share_snapshots_for_suspension',
                        lambda library_id, *, suspended: synced.append((library_id, suspended)) or 0)
    return store, client, synced


def _stop(client, library_id='bob', **body):
    return client.post(f'/api/library/all/{library_id}/suspend', headers=headers(password_auth.OWNER_USER_ID), json=body)


def test_only_the_admin_can_stop_and_not_a_library_they_belong_to(stoppable):
    _store, client, synced = stoppable
    assert client.post('/api/library/all/carol/suspend', headers=headers('bob')).status_code == 403
    assert _stop(client, password_auth.OWNER_USER_ID).status_code == 409
    assert _stop(client, 'nope').status_code == 404
    assert synced == []


def test_stopped_library_is_read_only_for_its_members_until_resumed(stoppable):
    store, client, synced = stoppable
    response = _stop(client, reason='Unpaid invoice')
    assert response.status_code == 200
    assert response.get_json()['suspension']['reason'] == 'Unpaid invoice'
    assert synced == [('bob', True)]

    bob = headers('bob')
    refused = client.post('/api/library/rename', headers=bob, json={'name': 'Renamed'})
    assert refused.status_code == 423 and refused.get_json()['code'] == 'library_suspended'
    assert client.post('/api/library/invite', headers=bob, json={'email': 'x@example.com'}).status_code == 423
    assert client.get('/api/photos/image/IMG_1.jpg', headers=bob).status_code == 423   # originals
    mine = client.get('/api/library/mine', headers=bob)
    assert mine.status_code == 200 and mine.get_json()['suspendedAt'] > 0
    assert 'Unpaid invoice' not in mine.get_data(as_text=True)
    # Another library is untouched.
    assert client.post('/api/library/rename', headers=headers('carol'), json={'name': 'Mine'}).status_code == 200
    # Overview shows the state; the audit log records who did it.
    listed = {lib['libraryId']: lib for lib in client.get('/api/library/all', headers=headers(password_auth.OWNER_USER_ID)).get_json()['libraries']}
    assert listed['bob']['suspension']['suspendedBy'] == password_auth.OWNER_USER_ID
    assert listed['carol']['suspension'] is None

    resumed = client.post('/api/library/all/bob/resume', headers=headers(password_auth.OWNER_USER_ID))
    assert resumed.status_code == 200 and resumed.get_json()['suspension'] is None
    assert synced[-1] == ('bob', False)
    assert client.post('/api/library/rename', headers=bob, json={'name': 'Renamed'}).status_code == 200
    assert 'suspendedAt' not in store.get_library('bob')


def test_share_links_into_a_stopped_library_are_unavailable(stoppable, monkeypatch):
    _store, client, _synced = stoppable
    album = {'PartitionKey': 'bob', 'RowKey': 'a1', 'publicToken': 't1'}
    monkeypatch.setattr(app, '_find_album_by_share_token', lambda token: album)
    assert app._find_public_album_by_token('t1') is album
    _stop(client)
    assert app._find_public_album_by_token('t1') is None


def test_every_listed_endpoint_exists():
    """A renamed handler would silently fall out of the Stop rules."""
    for endpoint in app._SUSPENDED_ALLOWED_WRITES | app._SUSPENDED_BLOCKED_READS:
        blueprint, function = endpoint.split('.')
        module = importlib.import_module(f'routes.{blueprint}')
        assert callable(getattr(module, function, None)), endpoint


def test_stopped_library_views_previews_and_refuses_downloads(stoppable, monkeypatch):
    _store, client, _synced = stoppable
    monkeypatch.setattr(app, '_get_metadata_entity', lambda library, name: {'RowKey': name})
    monkeypatch.setattr(app, 'blob_service_client', object())
    monkeypatch.setattr(app, 'account_name', 'acct')
    monkeypatch.setattr(app, '_preview_access_response', lambda name, metadata: {'url': f'preview:{name}'})
    _stop(client)
    bob = headers('bob')
    viewed = client.get('/api/photos/access/image/IMG_1.jpg', headers=bob)
    assert viewed.status_code == 200 and viewed.get_json()['url'] == 'preview:IMG_1.jpg'
    assert client.get('/api/photos/access/image/IMG_1.jpg?download=1', headers=bob).status_code == 423
    monkeypatch.setattr(app, 'lookup_access_entries', lambda library, names: {n: {'RowKey': n} for n in names})
    batch = client.post('/api/photos/access-batch', headers=bob, json={'kind': 'image', 'filenames': ['IMG_1.jpg']})
    assert batch.status_code == 200 and batch.get_json()['urls'] == {'IMG_1.jpg': 'preview:IMG_1.jpg'}


def test_a_member_can_still_leave_a_stopped_library(stoppable):
    store, client, _synced = stoppable
    assert _stop(client).status_code == 200
    # carol is viewing bob's stopped library when she leaves it.
    in_bob = {'Authorization': f'Bearer {app._issue_session_for("carol", library_id="bob")}'}
    assert client.post('/api/library/leave', headers=in_bob, json={'libraryId': 'bob'}).status_code == 200
    assert not store.is_member('carol', 'bob')
