from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import app
import index_events
from routes import tools, index_events as event_routes


@pytest.mark.parametrize('handler,path', [
    (event_routes.negotiate_index_events, '/api/index-events/negotiate'),
    (tools.negotiate_index_events, '/api/tools/index-events/negotiate'),
])
def test_negotiate_binds_to_authenticated_library_without_send_or_join_permissions(monkeypatch, handler, path):
    client=SimpleNamespace(get_client_access_token=Mock(return_value={'url':'wss://service/client?token=private'}))
    monkeypatch.setenv('INDEX_EVENTS_ENDPOINT','https://service')
    monkeypatch.setattr(index_events,'_client',lambda:client)
    monkeypatch.setattr(app,'_require_user_id',lambda:('library-A',None))
    with app.app.test_request_context(path, method='POST',json={'libraryId':'library-B'}):
        response=handler()
    assert response.headers['Cache-Control']=='no-store'
    assert response.get_json()['libraryId']=='library-A'
    client.get_client_access_token.assert_called_once_with(groups=[index_events.group('library-A')],roles=[],minutes_to_expire=5)


@pytest.mark.parametrize('handler', [event_routes.negotiate_index_events, tools.negotiate_index_events])
def test_negotiation_requires_authentication(monkeypatch, handler):
    monkeypatch.setattr(app,'_require_user_id',lambda:(None,('unauthorized',401)))
    assert handler()==('unauthorized',401)


def test_core_negotiation_handles_service_failure_without_indexer_fallback(monkeypatch):
    monkeypatch.setattr(app, '_require_user_id', lambda: ('library-A', None))
    monkeypatch.setattr(index_events, 'negotiate', Mock(side_effect=OSError('offline')))
    with app.app.test_client() as client:
        response = client.post('/api/index-events/negotiate', json={})
    assert response.status_code == 503
    assert response.get_json() == {'available': False}


@pytest.mark.parametrize('status,result,expected',[
    ('done',{},True),('failed',{},False),('queued',{},False),
    ('done',{'status':'deferred'},False),('done',{'status':'no_base'},False),
])
def test_only_completed_publications_emit_push(monkeypatch,status,result,expected):
    monkeypatch.setenv('INDEX_EVENTS_ENDPOINT','https://service')
    monkeypatch.setattr(app,'_get_job_row',lambda *a:{'status':status,'result':result})
    send=Mock()
    monkeypatch.setattr(index_events,'publish',send)
    app._notify_index_ready('A','job','search')
    assert bool(send.call_count)==expected


def test_push_failure_cannot_fail_the_index_job(monkeypatch):
    monkeypatch.setenv('INDEX_EVENTS_ENDPOINT','https://service')
    monkeypatch.setattr(app,'_get_job_row',lambda *a:{'status':'done'})
    monkeypatch.setattr(index_events,'publish',Mock(side_effect=OSError('offline')))
    app._notify_index_ready('A','job','people')


def test_push_disabled_has_no_external_dependency(monkeypatch):
    monkeypatch.delenv('INDEX_EVENTS_ENDPOINT',raising=False)
    assert index_events.negotiate('A')=={'available':False}


def _capture(monkeypatch):
    sent = []
    monkeypatch.setenv('INDEX_EVENTS_ENDPOINT', 'https://service')
    monkeypatch.setattr(index_events, '_enqueue', lambda key, message: sent.append((key, message)))
    index_events._budget.update(day=None, used=0)
    return sent


def test_processing_push_is_disabled_without_an_endpoint(monkeypatch):
    monkeypatch.delenv('INDEX_EVENTS_ENDPOINT', raising=False)
    index_events._pending.clear()
    index_events.publish_processing('A', 'wave-1')
    assert not index_events._pending


def test_processing_push_coalesces_per_library_and_wave(monkeypatch):
    monkeypatch.setenv('INDEX_EVENTS_ENDPOINT', 'https://service')
    monkeypatch.setattr(index_events, '_running', True)  # keep the flush thread from starting
    index_events._pending.clear()
    index_events._budget.update(day=None, used=0)
    for _ in range(5):
        index_events.publish_processing('A', 'wave-1')
    index_events.publish_processing('A', 'wave-2')
    assert sorted(key[2] for key in index_events._pending) == ['wave-1', 'wave-2']
    assert index_events._pending[('A', 'processing', 'wave-1')] == {
        'type': 'processing', 'libraryId': 'A', 'waveId': 'wave-1', 'state': 'done'}
    assert index_events._budget['used'] == 2
    index_events._pending.clear()


def test_processing_push_stops_at_the_daily_budget(monkeypatch):
    sent = _capture(monkeypatch)
    monkeypatch.setattr(index_events, 'PROCESSING_DAILY_BUDGET', 3)
    for index in range(20):
        index_events.publish_processing('A', f'wave-{index}')
    assert len(sent) == 3


def test_job_push_names_the_job_and_its_end_state(monkeypatch):
    sent = _capture(monkeypatch)
    index_events._job_budget.update(day=None, used=0)
    assert index_events.publish_job('A', 'job-1', 'partial') is True
    assert sent == [(('A', 'job', 'job-1'), {'type': 'job', 'libraryId': 'A', 'jobId': 'job-1', 'status': 'partial'})]


def test_job_push_is_disabled_without_an_endpoint(monkeypatch):
    monkeypatch.delenv('INDEX_EVENTS_ENDPOINT', raising=False)
    assert index_events.publish_job('A', 'job-1', 'done') is False


def test_job_push_coalesces_per_job_and_stops_at_its_own_budget(monkeypatch):
    monkeypatch.setenv('INDEX_EVENTS_ENDPOINT', 'https://service')
    monkeypatch.setattr(index_events, '_running', True)  # keep the flush thread from starting
    index_events._pending.clear()
    index_events._job_budget.update(day=None, used=0)
    monkeypatch.setattr(index_events, 'JOB_DAILY_BUDGET', 2)
    for _ in range(4):
        index_events.publish_job('A', 'job-1', 'done')
    assert index_events._job_budget['used'] == 1  # one job, one share
    assert index_events.publish_job('A', 'job-2', 'done') is True
    assert index_events.publish_job('A', 'job-3', 'done') is False
    # The job share leaves the processing and progress shares alone.
    assert index_events._budget['used'] == 0 and index_events._progress['used'] == 0
    index_events._pending.clear()


def _job_pushes(monkeypatch):
    pushed = []
    monkeypatch.setattr(index_events, 'publish_job', lambda library, job_id, status: pushed.append((library, job_id, status)))
    return pushed


@pytest.mark.parametrize('status', ['done', 'partial', 'failed'])
def test_a_job_end_is_pushed_to_its_library(monkeypatch, status):
    from tests.fakes import FakeTable
    monkeypatch.setattr(app, 'jobs_table_client', FakeTable())
    pushed = _job_pushes(monkeypatch)
    app._upsert_job_status('job-1', 'lib', 'photo_soft_delete', status)
    assert pushed == [('lib', 'job-1', status)]


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_a_job_that_is_still_open_pushes_nothing(monkeypatch, status):
    from tests.fakes import FakeTable
    monkeypatch.setattr(app, 'jobs_table_client', FakeTable())
    pushed = _job_pushes(monkeypatch)
    app._upsert_job_status('job-1', 'lib', 'photo_soft_delete', status)
    assert pushed == []


@pytest.mark.parametrize('job_type', ['ipwork', 'index_build', 'upload_wave', 'media_preview'])
def test_jobs_with_their_own_signal_push_nothing(monkeypatch, job_type):
    from tests.fakes import FakeTable
    monkeypatch.setattr(app, 'jobs_table_client', FakeTable())
    pushed = _job_pushes(monkeypatch)
    app._upsert_job_status('job-1', 'lib', job_type, 'done')
    assert pushed == []


def test_a_library_job_pushes_to_the_library_not_the_account(monkeypatch):
    from tests.fakes import FakeTable
    monkeypatch.setattr(app, 'jobs_table_client', FakeTable())
    pushed = _job_pushes(monkeypatch)
    app._upsert_job_status('clean-1', 'account-7', 'library_clean', 'done', libraryId='lib-9')
    assert pushed == [('lib-9', 'clean-1', 'done')]


def test_a_failed_push_does_not_fail_the_job_write(monkeypatch):
    from tests.fakes import FakeTable
    table = FakeTable()
    monkeypatch.setattr(app, 'jobs_table_client', table)
    monkeypatch.setattr(index_events, 'publish_job', Mock(side_effect=OSError('offline')))
    app._upsert_job_status('job-1', 'lib', 'photo_soft_delete', 'done')
    assert table.rows[('lib', 'job-1')]['status'] == 'done'


def test_a_dead_job_failed_on_read_is_pushed(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from tests.fakes import FakeTable
    table = FakeTable()
    monkeypatch.setattr(app, 'jobs_table_client', table)
    pushed = _job_pushes(monkeypatch)
    old = (datetime.now(timezone.utc) - timedelta(minutes=app.CLUSTERING_ACTIVE_JOB_STALE_MINUTES + 5)).isoformat()
    row = {'PartitionKey': 'lib', 'RowKey': 'j', 'jobId': 'j', 'jobType': 'photo_soft_delete', 'status': 'running', 'updatedAt': old}
    assert app._expire_if_stale('lib', row) is True
    assert pushed == [('lib', 'j', 'failed')]


def test_a_queued_job_waits_longer_than_a_running_job_before_it_counts_as_lost(monkeypatch):
    from datetime import datetime, timedelta, timezone
    calls = []
    monkeypatch.setattr(app, '_upsert_job_status', lambda *a, **k: calls.append(a))
    old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    queued = {'jobId': 'j1', 'status': 'queued', 'updatedAt': old, 'jobType': 'photo_hard_delete'}
    running = dict(queued, jobId='j2', status='running')
    assert app._expire_if_stale('lib', queued) is False
    assert app._expire_if_stale('lib', running) is True
    very_old = (datetime.now(timezone.utc) - timedelta(minutes=app.QUEUED_JOB_STALE_MINUTES + 5)).isoformat()
    assert app._expire_if_stale('lib', dict(queued, updatedAt=very_old)) is True
