"""Which queue a queued job goes to: the core lane or the cluster app (library-ops)."""
import json

import pytest

import app
import index_events
import job_lanes
from tests.fakes import FakeTable


@pytest.fixture
def lane_on(monkeypatch):
    monkeypatch.setenv('CORE_LANE_ENABLED', 'true')


def test_the_caps_follow_the_120_second_budget():
    assert job_lanes.JOB_BUDGET_SECONDS == 120
    assert job_lanes.core_cap('photo_restore') == 1475      # (120 - 2) / 0.08
    assert job_lanes.core_cap('photo_soft_delete') == 705   # 120 / 0.17
    assert job_lanes.core_cap('photo_rate') == 631
    assert job_lanes.core_cap('photo_set_date') == 631
    assert job_lanes.core_cap('album_add_photos') == 2000   # the largest inline album, not the time


@pytest.mark.parametrize('job_type', [
    'photo_hard_delete', 'people_delete', 'faces_delete', 'people_merge_batch', 'smart_album_create',
    'library_clean', 'library_download', 'clustering', '',
])
def test_other_job_types_never_get_a_core_lane_cap(job_type):
    assert job_lanes.core_cap(job_type) == 0


def test_the_lane_is_off_unless_the_switch_is_on(monkeypatch):
    monkeypatch.delenv('CORE_LANE_ENABLED', raising=False)
    assert job_lanes.lane_for('photo_restore', 600) == job_lanes.OPS


def test_a_job_within_the_cap_goes_to_the_core_lane(lane_on):
    assert job_lanes.lane_for('photo_restore', 600) == job_lanes.CORE
    assert job_lanes.lane_for('photo_restore', 1475) == job_lanes.CORE


def test_a_job_above_the_cap_goes_to_the_cluster_app(lane_on):
    assert job_lanes.lane_for('photo_restore', 1476) == job_lanes.OPS
    assert job_lanes.lane_for('photo_rate', 632) == job_lanes.OPS


def test_an_empty_job_and_a_purge_stay_with_the_cluster_app(lane_on):
    assert job_lanes.lane_for('photo_restore', 0) == job_lanes.OPS
    assert job_lanes.lane_for('photo_hard_delete', 10) == job_lanes.OPS


@pytest.mark.parametrize('value', ['1', 'true', 'YES', 'on'])
def test_the_switch_reads_the_usual_spellings(monkeypatch, value):
    monkeypatch.setenv('CORE_LANE_ENABLED', value)
    assert job_lanes.enabled() is True


class Queue:
    def __init__(self):
        self.sent = []

    def send_message(self, body, visibility_timeout=None):
        self.sent.append((json.loads(body), visibility_timeout))


@pytest.fixture
def queues(monkeypatch):
    ops, core = Queue(), Queue()
    monkeypatch.setattr(app, 'library_ops_queue_client', ops)
    monkeypatch.setattr(app, 'core_lane_queue_client', core)
    monkeypatch.setattr(app, 'upload_file_to_blob', lambda *a, **k: None)
    monkeypatch.setattr(app, '_delete_blob_if_present', lambda *a, **k: None)
    monkeypatch.setattr(app, 'jobs_table_client', FakeTable())
    monkeypatch.setattr(index_events, 'publish_job', lambda *a: None)
    return ops, core


def names(count):
    return [f'p{i}.jpg' for i in range(count)]


def test_enqueue_sends_a_small_restore_to_the_core_lane(lane_on, queues):
    ops, core = queues
    out = app._enqueue_photo_restore_job('u1', names(600))
    assert out['status'] == 'queued'
    assert ops.sent == []
    assert [m['lane'] for m, _ in core.sent] == ['core'] and core.sent[0][0]['type'] == 'photo_restore'


def test_enqueue_sends_a_large_restore_to_the_cluster_app(lane_on, queues):
    ops, core = queues
    app._enqueue_photo_restore_job('u1', names(1500))
    assert core.sent == []
    assert [m['lane'] for m, _ in ops.sent] == ['ops']


def test_enqueue_keeps_purge_in_the_cluster_app(lane_on, queues):
    ops, core = queues
    app._enqueue_photo_hard_delete_job('u1', names(10))
    assert core.sent == [] and len(ops.sent) == 1


def test_enqueue_uses_the_cluster_app_when_the_switch_is_off(monkeypatch, queues):
    monkeypatch.delenv('CORE_LANE_ENABLED', raising=False)
    ops, core = queues
    app._enqueue_photo_restore_job('u1', names(600))
    assert core.sent == [] and len(ops.sent) == 1


def test_enqueue_falls_back_when_there_is_no_core_lane_queue(lane_on, monkeypatch, queues):
    ops, _ = queues
    monkeypatch.setattr(app, 'core_lane_queue_client', None)
    app._enqueue_photo_restore_job('u1', names(600))
    assert len(ops.sent) == 1 and ops.sent[0][0]['lane'] == 'ops'


def test_a_waiting_rate_job_goes_back_to_its_own_lane(lane_on, monkeypatch, queues):
    ops, core = queues
    monkeypatch.setattr(app, '_earlier_photo_metadata_job_live', lambda *a: True)
    monkeypatch.setattr(app, '_upsert_job_status', lambda *a, **k: None)
    payload = {'type': 'photo_rate', 'payloadBlobName': 'b', 'submittedAt': 't', 'lane': 'core', 'deferrals': 2}
    app._run_photo_metadata_job('photo_rate', 'u1', 'j1', payload)
    assert ops.sent == []
    body, delay = core.sent[0]
    assert body['lane'] == 'core' and body['deferrals'] == 3 and delay == app.PHOTO_METADATA_DEFER_SECONDS


def test_a_waiting_rate_job_from_before_the_lane_goes_to_the_cluster_app(lane_on, monkeypatch, queues):
    ops, core = queues
    monkeypatch.setattr(app, '_earlier_photo_metadata_job_live', lambda *a: True)
    monkeypatch.setattr(app, '_upsert_job_status', lambda *a, **k: None)
    app._run_photo_metadata_job('photo_rate', 'u1', 'j1', {'payloadBlobName': 'b', 'submittedAt': 't'})
    assert core.sent == [] and ops.sent[0][0]['lane'] == 'ops'
