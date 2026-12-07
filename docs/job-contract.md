# Job contract (as of 2026-12-07)

Every long user action runs as a queued job. This file states the rules. Step 1 of the build
added the base; later steps move each action onto it.

## States

`queued`, `running`, `done`, `partial`, `failed`. `skipped` exists for per-photo processing only.
`partial` means some items finished and some failed. The bulk photo jobs (delete, purge, restore)
write `partial` when some photos failed, and `failed` when none changed.

## Job row (table `photojobs`)

Existing fields: `status`, `jobType`, `totalItems`, `processedItems`, `result`, `error`,
`updatedAt`. Added by the contract:

| Field | Meaning |
|---|---|
| `failedItems` | Count of items that failed. |
| `errorCode` | One of `queue_unavailable`, `payload_missing`, `worker_lost`, `internal`. The client maps it to wording. `error` stays as free text for older readers. |
| `dedupeKey` | Key of the one active job allowed for this action in this library. |

`job_contract.claim_job` takes the slot for a key. It writes a claim row (`RowKey` starts with
`claim!`) that has no `status` and no `updatedAt`, so no job list shows it.

## Reads (core)

- `GET /api/jobs?ids=a,b` reads the named jobs by point read. At most 50 ids. An unknown id returns `unknown`.
- `GET /api/jobs/active` lists the jobs that are queued or running. It leaves out per-photo (`ipwork`) jobs.

Both answer `Cache-Control: no-store`. Both mark a dead job `failed` with `errorCode: worker_lost`.
The older `GET /api/jobs/status` stays on the indexer until the browser stops using it.

Each job view also has `percent`, `activeText` (for example `Deleting 3000 photos… 40%`), and the
fields above. `activeText` is empty once the job ends.

## Wake-up (Web PubSub, Free_F1)

When a job ends (`done`, `partial` or `failed`), the process that writes the end state sends one
`{type: 'job', libraryId, jobId, status}` message to the library group. It carries no result. The
browser reads the job by id. Per-photo (`ipwork`), index build, upload wave and preview jobs send
nothing: each has its own signal.

- Budget: `JOB_DAILY_BUDGET` (1500 jobs a day per sending process), separate from the processing
  and progress shares. Past it, the browser keeps polling. The total stays under the 20,000 a day of
  Free_F1. Do not move to a paid tier for this.
- Polling stays the fallback. With the socket up, the browser reads every 60 s as a safety read.
  With the socket down, it reads every 5 s, then 15 s, then 30 s.
- The socket stays open only while index work is in demand. A followed job counts as demand.

## Rules for a new job type

1. Write `queued` before the queue send. Write `running` with `processedItems` after each chunk.
2. Make each chunk safe to repeat. After a redelivery, continue from `processedItems`.
3. End with one terminal write. Write `errorCode`, not only free text.
4. Add the verb and noun to `_JOB_ACTIVE_WORDING` in `app.py`.

## Bulk photo jobs (delete, purge, restore)

One shared path in `app.py` (`_enqueue_bulk_photo_job`, `_run_bulk_photo_job`) runs all three.

- The request queues at a size limit: `BULK_MUTATION_ASYNC_THRESHOLD` (500) for delete and purge,
  `RESTORE_ASYNC_THRESHOLD` (200) for restore. Below it, the request runs the work and answers `200`.
  At or above it, the request answers `202` with `{status: 'queued', jobId, accepted}`.
- One active job per library, action and photo list (`dedupeKey`). A repeat request answers `202`
  with the first job id. The client follows the same job.
- When some photos fail, the worker keeps their names in a blob. `GET /api/jobs/<jobId>/failed-items`
  returns `{filenames}` (up to 5000). The job view has `hasFailedList`. The browser rolls back only
  those photos.

## Album jobs

- `album_add_photos`: an add of `ALBUM_ADD_ASYNC_THRESHOLD` (500) photos or more to one album queues.
  Below it, the request runs the add and answers `200`. A repeat of the same photos for the same
  album joins the active job. Missing photos make the job `partial`. The browser reads the album
  again, because the job keeps no failed list for an add.
- `smart_album_create`: always queues, because every rule scans the whole library. One rule runs once
  at a time for a library. The job view has `albumId` when it made an album. The browser call ends
  when the job ends.
- Remove, rename, delete and purge of albums stay in the request: each is one row or one batch.

## People jobs

All three share the bulk runner. The queued item is a person id, a face id, or one JSON merge pair.

- `people_delete`: a delete of 20 people or more queues. The metadata rebuild and the People index
  request run once at the end. A partial end keeps the failed ids (`hasFailedList`).
- `faces_delete`: a delete of 500 faces or more queues. The worker runs it in chunks of 1000.
- `people_merge_batch`: a batch of 10 pairs or more queues. The identity propagation is still one
  job for all named targets. Its job id is not in the batch job's view: the browser adopts it from
  the active job read.
- A single merge, a single delete, and the suggestion pairs below the limits stay in the request.
- `POST /api/people/assign-unclustered` already queues a `people_recluster` job. It has no change.

## Rate and date jobs

`photo_rate` and `photo_set_date` use the bulk runner. A request for `PHOTO_METADATA_ASYNC_THRESHOLD`
(500) photos or more queues. Below it, the request runs the write and answers `200`. A bad rating or
date answers `400` before anything queues. The job writes `PHOTO_METADATA_JOB_CHUNK` (500) photos at a
time, refreshes the index after each chunk, and reports progress.

- The same photos with the same value join the active job. The same photos with a different value are
  a new job.
- One rate or date job runs at a time for a library, oldest first (`submittedAt`), so the last request
  wins. A job that must wait goes back to the queue for 30 s, stays `queued`, and refreshes its row.
  After 720 waits (6 hours) it fails. A dead earlier job (row not written for the stale limit) does not
  block.
- A small rate or date that runs in the request does not wait for a queued job. If the same photo gets
  a small edit while a large job runs, the large job can write over it.
- The job keeps the names of failed photos in a blob (`hasFailedList`). The browser keeps the edits
  pending while the job runs and rolls back only the failed photos.
- A new job type that reaches an old worker goes back to the queue. Deploy the worker first.
