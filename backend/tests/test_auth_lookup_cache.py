"""The per-request account/membership lookups are memoised for a few seconds.

Changes made through this store apply at once; changes another replica made are
seen within AUTH_CACHE_SECONDS; storage errors are never cached."""
import pytest
from azure.core.exceptions import ResourceNotFoundError

import library_utils


class _Table:
    def __init__(self):
        self.rows = {}
        self.reads = 0
        self.fail = False

    def get_entity(self, partition_key, row_key):
        self.reads += 1
        if self.fail:
            raise RuntimeError('storage down')
        try:
            return dict(self.rows[(partition_key, row_key)])
        except KeyError:
            raise ResourceNotFoundError('not found')

    def upsert_entity(self, entity):
        self.rows[(entity['PartitionKey'], entity['RowKey'])] = dict(entity)

    def delete_entity(self, partition_key, row_key, **_):
        self.rows.pop((partition_key, row_key), None)


@pytest.fixture
def store():
    users, members = _Table(), _Table()
    s = library_utils.LibraryStore(users_table=users, libraries_table=_Table(), memberships_table=members,
                                   invites_table=_Table(), audit_table=_Table())
    users.rows[(library_utils._USER_PK, 'u1')] = {'PartitionKey': library_utils._USER_PK, 'RowKey': 'u1', 'tokenVersion': 1}
    return s


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(library_utils.time, 'monotonic', lambda: now[0])
    return now


def test_repeat_lookups_hit_storage_once_within_the_window(store, clock):
    for _ in range(5):
        assert store.get_user_cached('u1')['tokenVersion'] == 1
    assert store.users.reads == 1
    clock[0] += library_utils.AUTH_CACHE_SECONDS + 0.1
    store.get_user_cached('u1')
    assert store.users.reads == 2


def test_other_replica_change_is_seen_after_the_ttl(store, clock):
    assert store.get_user_cached('u1')['tokenVersion'] == 1
    store.users.rows[(library_utils._USER_PK, 'u1')]['tokenVersion'] = 2  # bumped elsewhere
    assert store.get_user_cached('u1')['tokenVersion'] == 1
    clock[0] += library_utils.AUTH_CACHE_SECONDS + 0.1
    assert store.get_user_cached('u1')['tokenVersion'] == 2


def test_local_token_bump_and_revocation_apply_immediately(store, clock):
    store.get_user_cached('u1')
    store.bump_token_version('u1')
    assert store.get_user_cached('u1')['tokenVersion'] == 2
    store.revoke_session('u1', 'jti-1', 9999999999)
    assert store.session_revoked(store.get_user_cached('u1'), 'jti-1')


def test_local_membership_removal_applies_immediately(store, clock):
    key = (library_utils._MEMBER_LIB_PREFIX + 'lib1', 'u1')
    store.memberships.rows[key] = {'PartitionKey': key[0], 'RowKey': 'u1'}
    assert store.get_membership_cached('u1', 'lib1') is not None
    store.remove_membership('u1', 'lib1')
    assert store.get_membership_cached('u1', 'lib1') is None


def test_absent_row_is_cached_briefly_and_deleted_account_is_seen_locally(store, clock):
    assert store.get_user_cached('ghost') is None
    assert store.get_user_cached('ghost') is None
    assert store.users.reads == 1
    store.get_user_cached('u1')
    store.delete_user('u1')
    assert store.get_user_cached('u1') is None


def test_storage_errors_raise_and_are_not_cached(store, clock):
    store.users.fail = True
    with pytest.raises(RuntimeError):
        store.get_user_cached('u1')
    store.users.fail = False
    assert store.get_user_cached('u1') is not None


def test_callers_cannot_mutate_the_cached_row(store, clock):
    store.get_user_cached('u1')['tokenVersion'] = 99
    assert store.get_user_cached('u1')['tokenVersion'] == 1
