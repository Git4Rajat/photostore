"""Shared contract for long user actions that run as queued jobs.

A job is one row in the jobs table. This module holds the parts every job type
shares: the states, the error codes, the extra fields a client reads, the
one-active-job-per-key claim, and the id list a client sends when it asks for
the state of the jobs it follows. Job type wording stays in app._humanize_job.
"""
import hashlib
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

QUEUED = 'queued'
RUNNING = 'running'
DONE = 'done'
PARTIAL = 'partial'
FAILED = 'failed'

ACTIVE_STATES = frozenset({QUEUED, RUNNING})
# 'skipped' is a final state that only per-photo processing jobs write.
TERMINAL_STATES = frozenset({DONE, PARTIAL, FAILED, 'skipped'})

# A client maps a code to wording. Free text in `error` stays for older readers.
ERROR_MESSAGES = {
    'queue_unavailable': 'The work could not be queued. Try again.',
    'payload_missing': 'The request data is gone. Start the action again.',
    'members_present': 'Remove all other members before deleting this library.',
    'worker_lost': 'The work stopped before it finished. Try again.',
    'internal': 'Something went wrong. Try again.',
}
DEFAULT_ERROR_CODE = 'internal'

MAX_IDS = 50
MAX_ID_LENGTH = 200

_CLAIM_PREFIX = 'claim!'


def error_message(code: Optional[str]) -> str:
    return ERROR_MESSAGES.get(str(code or ''), ERROR_MESSAGES[DEFAULT_ERROR_CODE])


def percent(row: Dict) -> Optional[int]:
    """Whole percent of items processed, or None when the job has no item count."""
    try:
        total = int(row.get('totalItems') or 0)
        processed = int(row.get('processedItems') or 0)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    return max(0, min(100, processed * 100 // total))


def contract_fields(row: Dict) -> Dict:
    """The fields every job view carries, whatever its type."""
    def count(name: str) -> int:
        try:
            return max(0, int(row.get(name) or 0))
        except (TypeError, ValueError):
            return 0

    return {
        'totalItems': count('totalItems'),
        'processedItems': count('processedItems'),
        'failedItems': count('failedItems'),
        'percent': percent(row),
        'errorCode': str(row.get('errorCode') or '') or None,
        'dedupeKey': str(row.get('dedupeKey') or '') or None,
        'hasFailedList': bool(row.get('failedItemsBlob')),
    }


def parse_ids(raw: Optional[str]) -> List[str]:
    """Job ids from a comma list: trimmed, unique, in order, bounded."""
    ids: List[str] = []
    seen = set()
    for part in str(raw or '').split(','):
        job_id = part.strip()
        if not job_id or len(job_id) > MAX_ID_LENGTH or job_id in seen:
            continue
        seen.add(job_id)
        ids.append(job_id)
        if len(ids) >= MAX_IDS:
            break
    return ids


def claim_row_key(dedupe_key: str) -> str:
    return _CLAIM_PREFIX + hashlib.sha256(str(dedupe_key).encode('utf-8')).hexdigest()[:40]


def claim_job(table, partition_key: str, dedupe_key: str, job_id: str,
              is_live: Callable[[str], bool]) -> Tuple[str, bool]:
    """Take the one active slot for `dedupe_key`. Returns (job_id, deduped).

    A claim row points at the job that owns the key. It has no `status` or
    `updatedAt`, so job listings never show it. When the pointed job is still
    live, the caller joins it and `deduped` is true. Otherwise the caller takes
    the slot with a conditional write, so two racing callers cannot both win.
    """
    row_key = claim_row_key(dedupe_key)
    claim = {
        'PartitionKey': partition_key, 'RowKey': row_key, 'jobId': job_id,
        'dedupeKey': dedupe_key, 'claimedAt': datetime.now(timezone.utc).isoformat(),
    }
    for _ in range(3):
        try:
            current = table.get_entity(partition_key=partition_key, row_key=row_key)
        except ResourceNotFoundError:
            current = None
        if current is None:
            try:
                table.create_entity(claim)
                return job_id, False
            except ResourceExistsError:
                continue
        owner = str(current.get('jobId') or '')
        if owner and owner != job_id and is_live(owner):
            return owner, True
        try:
            table.update_entity(
                claim, etag=current.metadata['etag'], match_condition=MatchConditions.IfNotModified)
            return job_id, False
        except ResourceModifiedError:
            continue
    # Lost three races in a row: join whoever holds the slot now.
    current = table.get_entity(partition_key=partition_key, row_key=row_key)
    return str(current.get('jobId') or job_id), True
