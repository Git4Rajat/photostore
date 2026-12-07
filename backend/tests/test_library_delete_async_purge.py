"""Delete library as a job: the request queues it, the worker purges first and removes the account last.

The old request removed the account at once, so the browser could not follow the purge. Now the
account stays until the purge ends (see app._run_library_delete_job and docs/job-contract.md).
"""
from __future__ import annotations

import json

import pytest

import app
import index_events
from routes.library_operations import library_delete
from tests.fakes import FakeTable


class _FakeLibraryStore:
    def __init__(self, members=None) -> None:
        self.members = members if members is not None else [{'userId': 'owner'}]
        self.calls: list[tuple] = []

    def list_library_members(self, library_id):
        return self.members

    def audit(self, library_id, actor, action, target):
        self.calls.append(('audit', library_id))

    def delete_all_invites(self, library_id):
        self.calls.append(('invites', library_id))

    def delete_all_memberships(self, library_id):
        self.calls.append(('memberships', library_id))

    def delete_library(self, library_id):
        self.calls.append(('library', library_id))

    def delete_user(self, account_id):
        self.calls.append(('user', account_id))

    def names(self):
        return [call[0] for call in self.calls]


class _FakeQueue:
    def __init__(self) -> None:
        self.messages = []

    def send_message(self, content):
        self.messages.append(json.loads(content))


@pytest.fixture
def env(monkeypatch):
    queue = _FakeQueue()
    store = _FakeLibraryStore()
    table = FakeTable()
    monkeypatch.setattr(app, 'clustering_queue_client', queue)
    monkeypatch.setattr(app, 'library_store', store)
    monkeypatch.setattr(app, 'jobs_table_client', table)
    monkeypatch.setattr(index_events, 'publish_job', lambda *a: None)
    monkeypatch.setattr(app, '_require_owner_context', lambda *a, **k: ('owner', 'lib1', None))
    monkeypatch.setattr(app.password_auth, 'OWNER_USER_ID', 'root-owner')
    monkeypatch.setattr(app, 'invalidate_user_vector_index_cache', lambda library_id: None)
    monkeypatch.setattr(app, 'invalidate_user_lexical_index_cache', lambda library_id: None)
    return queue, store, table


def _delete():
    with app.app.test_request_context('/api/library', method='DELETE'):
        response = library_delete()
    return response


def _run(job_id):
    payload = {'user_id': 'lib1', 'libraryId': 'lib1', 'type': 'library_delete_purge',
               'accountId': 'owner', 'jobId': job_id}
    app._handle_clustering_queue_payload(payload, job_id, 'lib1', 'library_delete_purge')


def test_request_queues_a_job_and_keeps_the_account(env, monkeypatch):
    queue, store, table = env
    called = []
    monkeypatch.setattr(app, '_purge_library_data', lambda *a, **k: called.append(a))

    response, status = _delete()
    body = response.get_json()

    assert status == 202
    assert body['status'] == 'queued' and body['accepted'] is True and body['jobId']
    assert store.names() == ['audit']  # nothing is removed in the request
    assert not called  # the purge does not run on the request thread
    assert len(queue.messages) == 1
    message = queue.messages[0]
    assert message['type'] == 'library_delete_purge'
    assert message['libraryId'] == 'lib1' and message['accountId'] == 'owner' and message['jobId'] == body['jobId']
    row = table.rows[('lib1', body['jobId'])]
    assert row['status'] == 'queued' and row['jobType'] == 'library_delete'


def test_a_repeat_request_joins_the_active_job(env):
    queue, _store, table = env
    first = _delete()[0].get_json()
    second = _delete()[0].get_json()
    assert second['jobId'] == first['jobId']
    assert len(queue.messages) == 1
    assert [k for k in table.rows if k[1].startswith('libdelete:')] == [('lib1', first['jobId'])]


def test_no_queue_answers_503_and_fails_the_job(env, monkeypatch):
    _queue, store, table = env
    monkeypatch.setattr(app, 'clustering_queue_client', None)
    response, status = _delete()
    assert status == 503
    row = table.rows[('lib1', response.get_json()['jobId'])]
    assert row['status'] == 'failed' and row['errorCode'] == 'queue_unavailable'
    assert store.names() == ['audit']


def test_other_members_and_the_primary_owner_are_still_refused(env, monkeypatch):
    _queue, store, _table = env
    store.members = [{'userId': 'owner'}, {'userId': 'friend'}]
    assert _delete()[1] == 409
    store.members = [{'userId': 'owner'}]
    monkeypatch.setattr(app.password_auth, 'OWNER_USER_ID', 'lib1')
    assert _delete()[1] == 400


def test_worker_purges_with_progress_then_removes_the_account_last(env, monkeypatch):
    _queue, store, table = env
    job_id = _delete()[0].get_json()['jobId']
    store.calls.clear()
    seen = []

    def purge(library_id, progress=None):
        seen.append(store.names())  # the account is still there while the data goes
        progress(2, 4)
        seen.append(dict(table.rows[('lib1', job_id)]))
        progress(4, 4)

    monkeypatch.setattr(app, '_purge_library_data', purge)
    _run(job_id)

    assert seen[0] == []
    assert seen[1]['status'] == 'running' and seen[1]['totalItems'] == 2 + 2 and seen[1]['processedItems'] == 2
    assert app._humanize_job(seen[1])['activeText'] == 'Deleting your library… 50%'
    assert table.rows[('lib1', job_id)]['status'] == 'done'
    assert store.names() == ['invites', 'memberships', 'library', 'user']
    view = app._humanize_job(table.rows[('lib1', job_id)])
    assert view['title'] == 'Library deleted' and view['activeText'] == ''


def test_a_failed_purge_keeps_the_library_and_the_account(env, monkeypatch):
    _queue, store, table = env
    job_id = _delete()[0].get_json()['jobId']
    store.calls.clear()
    monkeypatch.setattr(app, '_purge_library_data', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    _run(job_id)  # must not raise
    row = table.rows[('lib1', job_id)]
    assert row['status'] == 'failed' and row['errorCode'] == 'internal'
    assert store.calls == []
    assert app._humanize_job(row)['title'] == 'Could not delete the library'
    # A failed job does not hold the slot: a new request starts a new job.
    assert _delete()[0].get_json()['jobId'] != job_id


def test_a_member_who_joined_after_the_request_fails_the_job(env, monkeypatch):
    _queue, store, table = env
    job_id = _delete()[0].get_json()['jobId']
    store.members = [{'userId': 'owner'}, {'userId': 'friend'}]
    store.calls.clear()
    monkeypatch.setattr(app, '_purge_library_data', lambda *a, **k: pytest.fail('purge must not run'))
    _run(job_id)
    row = table.rows[('lib1', job_id)]
    assert row['status'] == 'failed' and row['errorCode'] == 'members_present'
    assert store.calls == []


def test_a_removal_that_failed_after_done_finishes_on_redelivery_without_a_second_purge(env, monkeypatch):
    _queue, store, table = env
    job_id = _delete()[0].get_json()['jobId']
    monkeypatch.setattr(app, '_purge_library_data', lambda *a, **k: None)
    broken = {'on': True}
    original = store.delete_library

    def delete_library(library_id):
        if broken['on']:
            raise RuntimeError('storage blip')
        original(library_id)

    store.delete_library = delete_library
    with pytest.raises(RuntimeError):
        _run(job_id)
    assert table.rows[('lib1', job_id)]['status'] == 'done'

    broken['on'] = False
    monkeypatch.setattr(app, '_purge_library_data', lambda *a, **k: pytest.fail('purge ran twice'))
    _run(job_id)
    assert 'user' in store.names()


def test_a_message_from_before_the_job_still_purges_without_a_job_row(env, monkeypatch):
    _queue, store, table = env
    calls = []
    monkeypatch.setattr(app, '_purge_library_data', lambda library_id: calls.append(library_id))
    payload = {'user_id': 'lib1', 'libraryId': 'lib1', 'type': 'library_delete_purge'}
    app._handle_clustering_queue_payload(payload, '', 'lib1', 'library_delete_purge')
    assert calls == ['lib1']
    assert store.calls == [] and table.rows == {}


def test_the_purge_reports_one_step_per_table_plus_two(monkeypatch):
    import processing_cleanup
    monkeypatch.setattr(app.storage_utils_module, 'DURABLE_INDEX_UPDATES', False)
    monkeypatch.setattr(processing_cleanup, 'begin_library_cleanup', lambda *a, **k: None)
    monkeypatch.setattr(processing_cleanup, 'collect_library_artifacts', lambda *a, **k: None)
    monkeypatch.setattr(processing_cleanup, 'finish_library_cleanup', lambda *a, **k: None)
    monkeypatch.setattr(app, '_cleanup_library_shadow_rows', lambda library_id: None)
    monkeypatch.setattr(app, 'invalidate_image_names_cache', lambda library_id: None)
    for name in ('metadata', 'face', 'person', 'albums', 'merge', 'image_names', 'hash_index', 'embeddings'):
        monkeypatch.setattr(app, f'{name}_table_client', None)
    monkeypatch.setattr(app, 'metadata_table_client', FakeTable())
    monkeypatch.setattr(app, 'albums_table_client', FakeTable())
    steps = []
    purge = app._purge_library_data
    while hasattr(purge, '__wrapped__'):
        purge = purge.__wrapped__
    purge('lib1', progress=lambda done, total: steps.append((done, total)))
    assert steps == [(1, 4), (2, 4), (3, 4), (4, 4)]
