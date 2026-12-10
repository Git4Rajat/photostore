"""Job state reads for the browser, served by core.

A client that starts a long action gets a job id. It reads that job here, by id, with a point
read. It does not scan the partition and it does not wake the indexer, which still serves the
older /api/jobs/status list. See job_contract.py for the states and the extra fields.
"""
from flask import Blueprint

import threading
import time

import app
import job_contract

jobs_bp = Blueprint('jobs', __name__)

ACTIVE_JOBS_MAX = 50
# A client polls every second or two while its job waits. The list of what is ahead of it is read at most
# this often per library, because it is a partition query.
WAITING_LIST_TTL_SECONDS = 8.0
_waiting_lists = {}
_waiting_lock = threading.Lock()


def _no_store(body, status=200):
    response = app.jsonify(body)
    response.status_code = status
    response.headers['Cache-Control'] = 'no-store'
    return response


def _library_active_rows(user_id, fresh=False):
    """Queued and running job rows of a library, read at most once per WAITING_LIST_TTL_SECONDS."""
    now = time.monotonic()
    with _waiting_lock:
        cached = _waiting_lists.get(user_id)
        if cached and not fresh and now - cached[0] < WAITING_LIST_TTL_SECONDS:
            return cached[1]
    rows = list(app.jobs_table_client.query_entities(
        f"PartitionKey eq '{app._escape_odata(user_id)}' and (status eq 'queued' or status eq 'running')"
    ))
    with _waiting_lock:
        if len(_waiting_lists) > 200:
            _waiting_lists.clear()
        _waiting_lists[user_id] = (now, rows)
    return rows


def _say_what_queued_jobs_wait_for(user_id, views):
    """Fill ``waitingText`` on queued jobs. Reads the library's active jobs only when one is queued."""
    queued = [view for view in views if view['status'] == job_contract.QUEUED]
    if not queued:
        return
    try:
        rows = _library_active_rows(user_id)
    except Exception:
        app.app.logger.warning('Could not list active jobs for %s', user_id, exc_info=True)
        return
    by_id = {str(row.get('jobId') or ''): row for row in rows}
    if any(view['jobId'] not in by_id for view in queued):
        # A job queued after the cached read: look again once so its text is not guessed.
        try:
            rows = _library_active_rows(user_id, fresh=True)
        except Exception:
            return
        by_id = {str(row.get('jobId') or ''): row for row in rows}
    for view in queued:
        row = by_id.get(view['jobId'])
        if row is not None:
            view['waitingText'] = app._job_waiting_text(row, rows)
        else:
            view['waitingText'] = 'Waiting for a worker to start.'


@jobs_bp.route('/api/jobs', methods=['GET'])
def jobs_by_ids():
    """State of the jobs a client follows: `?ids=a,b,c` (at most 50). Unknown ids come back as `unknown`."""
    user_id, error = app._require_user_id()
    if error:
        return error
    ids = job_contract.parse_ids(app.request.args.get('ids'))
    if app.jobs_table_client is None:
        return _no_store({'jobs': [], 'error': 'Jobs are not configured'}, 503)
    jobs = []
    for job_id in ids:
        try:
            row = app.jobs_table_client.get_entity(partition_key=user_id, row_key=job_id)
        except app.ResourceNotFoundError:
            jobs.append({'jobId': job_id, 'status': 'unknown', 'kind': 'job', 'title': '', 'message': '',
                         'activeText': '', **job_contract.contract_fields({})})
            continue
        except Exception:
            app.app.logger.warning('Could not read job %s for %s', job_id, user_id, exc_info=True)
            return _no_store({'jobs': [], 'error': 'Could not read jobs'}, 503)
        if app._expire_if_stale(user_id, row):
            row = dict(row, status=job_contract.FAILED, errorCode='worker_lost',
                       error='Job did not finish (worker restarted or timed out)')
        jobs.append(app._humanize_job(row))
    _say_what_queued_jobs_wait_for(user_id, jobs)
    return _no_store({'jobs': jobs})


@jobs_bp.route('/api/jobs/active', methods=['GET'])
def active_jobs():
    """Jobs still queued or running, for a client that starts or refreshes and holds no job ids.

    Per-photo processing jobs are left out: a bulk upload writes one per photo, and upload
    progress has its own read.
    """
    user_id, error = app._require_user_id()
    if error:
        return error
    if app.jobs_table_client is None:
        return _no_store({'jobs': []})
    try:
        rows = list(app.jobs_table_client.query_entities(
            f"PartitionKey eq '{app._escape_odata(user_id)}' and (status eq 'queued' or status eq 'running')"
        ))
    except Exception:
        app.app.logger.warning('Could not list active jobs for %s', user_id, exc_info=True)
        return _no_store({'jobs': [], 'error': 'Could not read jobs'}, 503)
    jobs = []
    for row in rows:
        if str(row.get('jobType') or '') == 'ipwork' or row.get('forwardedTo'):
            continue
        if app._expire_if_stale(user_id, row):
            continue
        jobs.append(app._humanize_job(row))
    by_id = {str(row.get('jobId') or ''): row for row in rows}
    for view in jobs:
        if view['status'] == job_contract.QUEUED and view['jobId'] in by_id:
            view['waitingText'] = app._job_waiting_text(by_id[view['jobId']], rows)
    jobs.sort(key=lambda job: job.get('updatedAt') or '', reverse=True)
    return _no_store({'jobs': jobs[:ACTIVE_JOBS_MAX]})
