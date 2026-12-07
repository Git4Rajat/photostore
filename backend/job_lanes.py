"""Which queue a queued job goes to: the core lane or the cluster app (library-ops).

The rule is docs/job-size-policy.md: a job runs in the core lane only if its expected total time stays within
JOB_BUDGET_SECONDS. A bigger job goes to the cluster app. Every number lives in COSTS, with its source.
Sync limits are not here: they stay with the routes.
"""
import os
from typing import Dict, NamedTuple, Optional

JOB_BUDGET_SECONDS = 120.0

CORE = 'core'
OPS = 'ops'


class Cost(NamedTuple):
    fixed_seconds: float
    seconds_per_item: float
    max_items: Optional[int]
    source: str


# Job types not listed here always go to the cluster app: purge (the face cascade does not fit a chunk),
# the people jobs (no timing yet), smart album (needs a library-size rule) and every other job type.
COSTS: Dict[str, Cost] = {
    'photo_restore': Cost(2.0, 0.08, None, 'measured, live, 2026-12-07 (499 photos 41 s)'),
    'photo_soft_delete': Cost(0.0, 0.17, None, 'provisional: queued 500 photos 87 s, 2026-12-07'),
    'photo_rate': Cost(0.0, 0.19, None, 'provisional: 500 photos 49 s in the request, 2026-12-07'),
    'photo_set_date': Cost(0.0, 0.19, None, 'provisional: 500 photos 94 s in the request, 2026-12-07'),
    # An album of up to 2,000 photos is one row; 800 photos took 1.5 s. Larger albums are not timed.
    'album_add_photos': Cost(0.0, 0.0025, 2000, 'measured up to 800 photos, 2026-12-07'),
}


def enabled() -> bool:
    return os.getenv('CORE_LANE_ENABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')


def core_cap(job_type: str) -> int:
    """Most items a job of this type may have and still run in the core lane. 0 when it never does."""
    cost = COSTS.get(job_type)
    if cost is None:
        return 0
    cap = int((JOB_BUDGET_SECONDS - cost.fixed_seconds) / cost.seconds_per_item)
    return max(0, min(cap, cost.max_items) if cost.max_items else cap)


def lane_for(job_type: str, items: int) -> str:
    if enabled() and 0 < int(items) <= core_cap(job_type):
        return CORE
    return OPS
