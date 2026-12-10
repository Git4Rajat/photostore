"""Job contract: helpers, wording, the claim slot and the core read routes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import app
import job_contract
from tests.fakes import FakeTable


def _now(minutes_ago=0):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _row(job_id, status, *, job_type='photo_soft_delete', minutes_ago=0, user_id='lib', **fields):
    return {'PartitionKey': user_id, 'RowKey': job_id, 'jobId': job_id, 'userId': user_id,
            'jobType': job_type, 'status': status, 'updatedAt': _now(minutes_ago), **fields}


@pytest.fixture
def jobs_table(monkeypatch):
    table = FakeTable()
    monkeypatch.setattr(app, 'jobs_table_client', table)
    monkeypatch.setattr(app, '_require_user_id', lambda *a, **k: ('lib', None))
    from routes import jobs as jobs_routes
    jobs_routes._waiting_lists.clear()
    return table


def _get(path):
    with app.app.test_client() as client:
        return client.get(path)


def test_parse_ids_trims_dedupes_and_bounds():
    assert job_contract.parse_ids(' a, b ,a,,c ') == ['a', 'b', 'c']
    assert job_contract.parse_ids(None) == []
    assert job_contract.parse_ids('x' * 201) == []
    many = ','.join(f'j{i}' for i in range(80))
    assert len(job_contract.parse_ids(many)) == job_contract.MAX_IDS


def test_percent_needs_a_total_and_stays_in_range():
    assert job_contract.percent({'totalItems': 200, 'processedItems': 50}) == 25
    assert job_contract.percent({'totalItems': 0, 'processedItems': 5}) is None
    assert job_contract.percent({'totalItems': 10, 'processedItems': 99}) == 100
    assert job_contract.percent({'totalItems': 'x'}) is None


def test_view_carries_contract_fields_and_active_text():
    row = _row('j1', 'running', totalItems=3000, processedItems=1200)
    view = app._humanize_job(row)
    assert view['percent'] == 40
    assert view['activeText'] == 'Deleting 3000 photos… 40%'
    assert view['failedItems'] == 0 and view['errorCode'] is None


def test_queued_view_says_it_waits():
    assert app._humanize_job(_row('j1', 'queued'))['activeText'] == 'Queued. Waiting for other work.'


def test_finished_view_has_no_active_text():
    assert app._humanize_job(_row('j1', 'done', totalItems=2))['activeText'] == ''


def test_partial_view_names_both_counts():
    view = app._humanize_job(_row('j1', 'partial', failedItems=12, processedItems=2988, totalItems=3000,
                                  result='{"deleted": 2988}'))
    assert view['title'] == 'Photos moved to trash with errors'
    assert view['message'] == '2988 photos moved. 12 failed.'
    assert view['failedItems'] == 12


def test_failed_view_uses_the_error_code_wording():
    view = app._humanize_job(_row('j1', 'failed', errorCode='queue_unavailable', error='Failed to queue'))
    assert view['message'] == job_contract.ERROR_MESSAGES['queue_unavailable']
    assert view['errorCode'] == 'queue_unavailable'


def test_failed_view_without_a_code_keeps_the_old_text():
    assert app._humanize_job(_row('j1', 'failed', error='Old text'))['message'] == 'Old text'


def test_claim_takes_a_free_slot_then_joins_a_live_job():
    table = FakeTable()
    first = job_contract.claim_job(table, 'lib', 'restore:lib', 'job-a', is_live=lambda _id: True)
    second = job_contract.claim_job(table, 'lib', 'restore:lib', 'job-b', is_live=lambda _id: True)
    assert first == ('job-a', False)
    assert second == ('job-a', True)


def test_claim_replaces_a_finished_job():
    table = FakeTable()
    job_contract.claim_job(table, 'lib', 'restore:lib', 'job-a', is_live=lambda _id: True)
    result = job_contract.claim_job(table, 'lib', 'restore:lib', 'job-b', is_live=lambda _id: False)
    assert result == ('job-b', False)
    again = job_contract.claim_job(table, 'lib', 'restore:lib', 'job-c', is_live=lambda _id: True)
    assert again == ('job-b', True)


def test_claim_keys_do_not_share_a_slot():
    table = FakeTable()
    job_contract.claim_job(table, 'lib', 'restore:lib', 'job-a', is_live=lambda _id: True)
    assert job_contract.claim_job(table, 'lib', 'delete:lib', 'job-b', is_live=lambda _id: True) == ('job-b', False)


def test_claim_rows_never_show_as_jobs(jobs_table):
    job_contract.claim_job(jobs_table, 'lib', 'restore:lib', 'job-a', is_live=lambda _id: True)
    body = _get('/api/jobs/active').get_json()
    assert body['jobs'] == []


def test_ids_route_returns_each_job_and_marks_unknown(jobs_table):
    jobs_table.upsert_entity(_row('j1', 'running', totalItems=10, processedItems=5))
    body = _get('/api/jobs?ids=j1,missing').get_json()
    states = {job['jobId']: job['status'] for job in body['jobs']}
    assert states == {'j1': 'running', 'missing': 'unknown'}


def test_ids_route_never_reads_another_library(jobs_table):
    jobs_table.upsert_entity(_row('j-other', 'running', user_id='other'))
    body = _get('/api/jobs?ids=j-other').get_json()
    assert body['jobs'][0]['status'] == 'unknown'


def test_ids_route_fails_a_dead_job_at_once(jobs_table):
    jobs_table.upsert_entity(_row('j1', 'running', minutes_ago=app.CLUSTERING_ACTIVE_JOB_STALE_MINUTES + 5))
    job = _get('/api/jobs?ids=j1').get_json()['jobs'][0]
    assert job['status'] == 'failed' and job['errorCode'] == 'worker_lost'
    assert jobs_table.rows[('lib', 'j1')]['status'] == 'failed'
    assert jobs_table.rows[('lib', 'j1')]['errorCode'] == 'worker_lost'


def test_active_route_lists_only_unfinished_jobs_and_skips_per_photo_rows(jobs_table):
    jobs_table.upsert_entity(_row('q', 'queued'))
    jobs_table.upsert_entity(_row('r', 'running'))
    jobs_table.upsert_entity(_row('d', 'done'))
    jobs_table.upsert_entity(_row('p', 'running', job_type='ipwork'))
    body = _get('/api/jobs/active').get_json()
    assert sorted(job['jobId'] for job in body['jobs']) == ['q', 'r']


def test_active_route_drops_a_dead_job(jobs_table):
    jobs_table.upsert_entity(_row('old', 'running', minutes_ago=app.CLUSTERING_ACTIVE_JOB_STALE_MINUTES + 5))
    assert _get('/api/jobs/active').get_json()['jobs'] == []


def test_read_routes_are_not_cached(jobs_table):
    assert _get('/api/jobs/active').headers['Cache-Control'] == 'no-store'
    assert _get('/api/jobs?ids=x').headers['Cache-Control'] == 'no-store'


def test_a_queued_job_says_what_it_waits_for(jobs_table):
    jobs_table.create_entity(_row('run', 'running', job_type='photo_hard_delete', minutes_ago=2, totalItems=24))
    jobs_table.create_entity(_row('q1', 'queued', job_type='photo_hard_delete', minutes_ago=1, totalItems=24))
    jobs_table.create_entity(_row('q2', 'queued', job_type='photo_restore', minutes_ago=0, totalItems=25))
    by_id = {job['jobId']: job for job in _get('/api/jobs?ids=q1,q2,run').get_json()['jobs']}
    assert by_id['q1']['waitingText'] == 'Waiting for 1 earlier task. Now: permanently deleting 24 photos.'
    assert by_id['q2']['waitingText'] == 'Waiting for 2 earlier tasks. Now: permanently deleting 24 photos.'
    assert by_id['q2']['workName'] == 'restoring 25 photos'
    assert by_id['run']['waitingText'] == ''


def test_a_queued_job_with_nothing_ahead_waits_for_a_worker(jobs_table):
    jobs_table.create_entity(_row('q1', 'queued', job_type='photo_rate', totalItems=3))
    job = _get('/api/jobs?ids=q1').get_json()['jobs'][0]
    assert job['waitingText'] == 'Waiting for a worker to start.'


def test_the_active_list_also_carries_the_waiting_text(jobs_table):
    jobs_table.create_entity(_row('run', 'running', job_type='photo_soft_delete', minutes_ago=2, totalItems=600))
    jobs_table.create_entity(_row('q1', 'queued', job_type='photo_restore', totalItems=10))
    jobs = {job['jobId']: job for job in _get('/api/jobs/active').get_json()['jobs']}
    assert jobs['q1']['waitingText'] == 'Waiting for 1 earlier task. Now: deleting 600 photos.'
