# Job size policy (draft, 2026-12-07)

This policy says when a user action runs in the request, when it runs as a queued job in core, and when it
goes to the heavy lane. It uses time budgets, not item counts. A count is a result of a time and a cost per item.

## Budgets (accepted by the owner on 2026-12-07)

- **Sync budget: 10 s.** An action runs in the request only if its expected time at the high end stays under 10 s.
- **Chunk budget: 30 s.** A queued job runs in chunks. Each chunk stays under 30 s and is safe to repeat.
- **Job budget: 120 s** (accepted 2026-12-07). A job runs in the core lane only if its expected total time is within
  120 s. A bigger job goes to the cluster app. A kill or a scale-down repeats at most one job, so at most 2 minutes
  of work. Note: a bulk job does not resume from `processedItems`. A repeat restarts the list, and photos already
  done come back as `not_found`. The job budget keeps that cost small.

## Lanes

1. **Sync in core.** Expected time within the sync budget.
2. **Queued job, run by a consumer thread in core (the core lane).** Every chunk fits the chunk budget and the whole job
   fits the job budget. The work needs only tables and blobs. It needs no FAISS or checkpoint state.
3. **Heavy lane (cluster app).** A chunk cannot fit the chunk budget, the job is over the job budget, or the work
   needs cluster-only state.

## Capacity rules

- One active job per library and action (`dedupeKey`). This exists.
- One queued job at a time per core replica (a file lock picks the consumer). The consumer takes no message while
  core is busy: CPU above 60% of its limit, CPU throttled, or memory above 75%. After 5 minutes of waiting it
  takes the message and runs with quarter-size chunks. Built in `backend/core_lane.py`.
- A request above `BULK_MUTATION_MAX_ITEMS` (100,000) is refused with a clear message. This exists.
- Every limit is one named constant with the date and source of its measurement. Change a limit only with a new timing.

## Limits from the measurements that exist

Source: live run on a 1,160-photo test library, 2026-12-07 (scratchpad `live_timings.py`), and code comments.
Cost per item is the high end of what was seen. "Provisional" means the number needs a new timing before it is final.

| Action | Cost seen | Sync up to | Chunk up to | Lane | Status |
|---|---|---|---|---|---|
| Restore | 2 s + 0.08 s a photo (499 photos, 41 s) | 100 | 350 | Core consumer | Measured |
| Purge | 10 photos 33 s; 99 photos 139 s, 19 deleted; chunks of 60 or fewer finish | 0 | none fits | Heavy lane | Measured. Decision 2026-12-07. |
| Soft delete | 500 photos queued: 87 s; 800: 73 s (includes a cold start) | 58 | 176 | Core consumer | Provisional. Request time hidden by write-behind. |
| Rate | 500 photos 49 s, 800 photos 25 s in the request | 50 | 150 | Core consumer | Provisional. Spread 25 to 49 s. |
| Set date | 500 photos 94 s, 800 photos 23 s in the request | 50 | 150 | Core consumer | Provisional. Spread 23 to 94 s. |
| Album add (album up to 2,000 photos) | 499 photos 0.17 s; 800 photos queued, 1.5 s | 800 | 800 | Sync in core | Measured up to 800 only. |
| Album add (album over 2,000 photos) | one row per photo, 100 per transaction | not known | not known | Not set | Not measured |
| Smart album | Scans the library: 130,000 photos about 200 s (code comment) | library of 6,000 | not chunked | Core consumer for libraries up to 20,000; heavy lane above | Provisional, one figure |
| Delete people | None | 20 (keep) | not known | Not set | Not measured |
| Delete faces | None | 500 (keep) | not known | Not set | Not measured |
| Merge batch | None | 10 pairs (keep) | not known | Not set | Not measured |

How the numbers come out:

- Restore: (10 - 2) / 0.08 = 100 sync, (30 - 2) / 0.08 = 350 per chunk.
- Soft delete: 87 s / 500 = 0.17 s a photo at the high end. 10 s gives 58, 30 s gives 176.
- Rate and date: 94 s / 500 = 0.19 s a photo at the high end. 10 s gives 50, 30 s gives 150.
- Smart album: 200 s / 130,000 = 1.5 ms a photo of the library. 10 s gives about 6,500, 30 s gives about 20,000.

## Core lane caps (items per job)

One table in `backend/job_lanes.py` (`COSTS`) holds the cost and its source. The cap is
(120 s - fixed cost) / cost per item. The switch is `CORE_LANE_ENABLED` (template parameter `coreLaneEnabled`,
default off). With the switch off, every job goes to the cluster app as before. Sync limits are unchanged.

| Job type | Cap | Source |
|---|---|---|
| Restore | 1,475 | Measured |
| Soft delete | 705 | Provisional |
| Rate | 631 | Provisional |
| Set date | 631 | Provisional |
| Album add | 2,000 (the largest inline album) | Measured up to 800 |
| Purge, people jobs, smart album, library jobs | none | Always the cluster app |

## What hides the real cost: write-behind

`WRITE_BEHIND_ENABLED` is on in the template and on photostore-core. Delete, rate, set-date, merge, undo, like and
label below the queue limit answer in about 0.1 s from memory. A background thread in core applies them later
(4 threads, 200 pending per library, memory only). A killed replica loses accepted work, and a failure after the
acknowledgement is only logged.

So a request time of 0.1 s for these actions is not the cost of the work. The rows marked "Provisional" use queued or
inline timings of 500 photos or more, which write-behind does not cover. Time these actions again with write-behind off
before the limits are final.

Queued job times include the cluster app starting from zero. In the data a 500-photo album add took 41 s and an
800-photo one took 1.5 s. Subtract the start before you read a job time as work.

## Gap between this table and the code

| Action | Code on main | Open PR #484 | Policy |
|---|---|---|---|
| Restore | queue at 500 | queue at 250 | queue above 100 |
| Purge | queue at 100 | always queue | always queue (heavy lane) |
| Soft delete | queue at 500 | no change | queue above 58 (provisional) |
| Rate and date | queue at 500, chunk 500 | no change | queue above 50, chunk 150 (provisional) |
| Album add | queue at 500 | no change | sync up to 800 |
| Delete people, faces, merge batch | queue at 20, 500, 10 | no change | keep until timed |

The code is not changed by this document.

## Decided (2026-12-07)

- The consumer is a thread inside core, on its own queue `photostore-core-lane` with a dead-letter queue.
- It yields to browsing, and it stops cleanly when gunicorn recycles a worker or the replica scales down.
- A scale rule on core (`core-lane-queue`, one replica per 3 messages) and a 90 s grace period keep a job alive.
  This needs a template redeploy. The redeploy rolls a core revision and must repeat the domain, email and
  origin-lockdown parameters.

## Not decided

- Timings for delete people, delete faces and merge batch, and for album add above 800.
- Timings for delete, rate and date with write-behind off. The caps above are provisional until then.
- A library-size rule for smart album, so it can use the core lane.
