"""Cross-process interval throttles for the index worker's periodic sweeps.

The worker scales to zero between waves, so an in-process timer restarts on
every cold start: the 2026-12 1 TB run paid recovery plus artifact GC on all
136 starts (nothing deleted) although the configured GC interval is 900 s.
The last-run stamp lives in the jobs table instead, shared by every replica
and surviving restarts. Any storage failure fails open to a run, which is the
previous every-cold-start behaviour.
"""
import logging
import math
import time

from azure.core import MatchConditions
from azure.core.exceptions import (ResourceExistsError, ResourceModifiedError,
                                   ResourceNotFoundError)
from azure.data.tables import UpdateMode

PARTITION = 'index-worker-throttle'
_logger = logging.getLogger(__name__)


class PersistedThrottle:
    def __init__(self, table, name, interval_seconds, *, clock=time.time):
        self.table = table
        self.name = name
        self.interval = float(interval_seconds)
        self.clock = clock

    def claim(self):
        """Return (run, age_seconds). Winning a claim stamps it for every process.

        age_seconds is how long ago the last run was when the claim is refused,
        else None.
        """
        if self.table is None:
            return True, None
        try:
            now = self.clock()
            try:
                row = self.table.get_entity(PARTITION, self.name)
            except ResourceNotFoundError:
                row = None
            if row is not None:
                age = now - float(row.get('lastRunAt') or 0)
                if 0 <= age < self.interval:
                    return False, age
            fresh = dict(PartitionKey=PARTITION, RowKey=self.name, lastRunAt=now)
            if row is None:
                self.table.create_entity(fresh)
            else:
                self.table.update_entity(fresh, mode=UpdateMode.REPLACE,
                                         etag=row.metadata['etag'],
                                         match_condition=MatchConditions.IfNotModified)
            return True, None
        except (ResourceExistsError, ResourceModifiedError):
            # Another process stamped between our read and write: it owns this run.
            return False, 0.0
        except Exception:
            _logger.warning('Index worker throttle %s unavailable; running', self.name, exc_info=True)
            return True, None


def align_wake_delay(delay, *, now=None, grid=None):
    """Round a deferred-queue delay up to the next wall-clock grid line.

    Each distinct due time wakes a scaled-to-zero replica (~27 s start, ~40 s
    idle tail). Snapping delayed deliveries from different libraries and stages
    onto shared lines lets one activation drain all of them. Delays shorter than
    one grid step stay exact: they are retry backoffs the caller wants promptly.
    """
    import os
    if grid is None:
        try:
            grid = float(os.getenv('WAKE_DELAY_ALIGN_SECONDS', '30'))
        except ValueError:
            grid = 30.0
    if not delay or grid <= 0 or delay < grid:
        return delay
    now = time.time() if now is None else now
    return math.ceil(math.ceil((now + delay) / grid) * grid - now)
