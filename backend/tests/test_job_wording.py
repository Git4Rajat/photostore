"""Active wording for queued job types: each type that reaches the Activity tray must name its work."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

import app

BACKEND = Path(__file__).resolve().parent.parent

# Queued types that must not have active wording. Each has its own signal or no tray entry.
NO_ACTIVE_WORDING = {
    'ipwork': 'one per photo; the photo tile shows the work',
    'ipwork_release_check': 'internal check, not a user action',
    'media_preview': 'the viewer shows the preview',
    'index_build': 'the index panel shows the work',
    'upload_wave': 'the upload overlay shows the work',
    'people_admin_repair': 'Tools page only; has no tray entry',
}


def _queued_literal_types():
    """Job types named in `_upsert_job_status(id, user, <type>, 'queued', ...)` calls in the backend."""
    found = set()
    for path in [BACKEND / 'app.py', *sorted((BACKEND / 'routes').glob('*.py'))]:
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call) or len(node.args) < 4:
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', '')
            status = node.args[3]
            if name != '_upsert_job_status' or not (isinstance(status, ast.Constant) and status.value == 'queued'):
                continue
            kind = node.args[2]
            if isinstance(kind, ast.Constant) and isinstance(kind.value, str):
                found.add(kind.value)
            elif isinstance(kind, ast.Name) and isinstance(getattr(app, kind.id, None), str):
                found.add(getattr(app, kind.id))
    return found


def _row(job_type, status='running', **fields):
    return {'jobId': 'j1', 'jobType': job_type, 'status': status, **fields}


def test_every_queued_job_type_has_active_wording_or_a_reason_not_to():
    types = _queued_literal_types()
    types |= set(app._clustering_job_types()) | set(app._BULK_RESULT_KEY)
    assert {'smart_album_create', 'library_clean', 'people_cluster'} <= types  # the scan finds real types
    # 'clustering' is the table type; its queue types carry the wording.
    missing = sorted(t for t in types - {'clustering'} if t not in app._JOB_ACTIVE_WORDING and t not in NO_ACTIVE_WORDING)
    assert not missing, f'Add these job types to _JOB_ACTIVE_WORDING in app.py: {missing}'


def test_a_type_with_wording_is_not_also_on_the_exempt_list():
    assert not set(NO_ACTIVE_WORDING) & set(app._JOB_ACTIVE_WORDING)


@pytest.mark.parametrize('queue_type, text', [
    ('people_cluster', 'Grouping faces into people…'),
    ('people_recluster', 'Sorting faces again…'),
    ('people_propagate', 'Looking for more faces…'),
    ('people_propagate_batch', 'Looking for more faces…'),
])
def test_clustering_jobs_name_their_work_by_queue_type(queue_type, text):
    assert app._humanize_job(_row('clustering', queueType=queue_type))['activeText'] == text


def test_clustering_row_without_queue_type_says_working():
    assert app._humanize_job(_row('clustering'))['activeText'] == 'Working…'


def test_clustering_job_that_waits_says_queued():
    view = app._humanize_job(_row('clustering', 'queued', queueType='people_recluster'))
    assert view['activeText'] == 'Queued. Waiting for other work.'


def test_clustering_jobs_store_their_queue_type(monkeypatch):
    rows = []
    monkeypatch.setattr(app, '_upsert_job_status', lambda job_id, user, kind, status, **f: rows.append((kind, status, f)))
    monkeypatch.setattr(app, 'clustering_queue_client', type('Q', (), {'send_message': lambda self, m: None})())
    monkeypatch.setattr(app, '_has_active_clustering_job', lambda user: None)
    monkeypatch.setattr(app, '_library_cut_over_to_waves', lambda user: False)
    app._enqueue_clustering_job('u', job_type='people_recluster')
    app._enqueue_propagate_batch_job('u', ['p1', 'p2'])
    assert [r[2]['queueType'] for r in rows] == ['people_recluster', 'people_propagate_batch']
