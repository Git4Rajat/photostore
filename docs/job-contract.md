# Job contract (as of 2026-12-07)

Every long user action runs as a queued job. This file states the rules. Step 1 of the build
added the base; later steps move each action onto it.

## States

`queued`, `running`, `done`, `partial`, `failed`. `skipped` exists for per-photo processing only.
`partial` means some items finished and some failed. The writers of the two bulk delete jobs
still write `done`. They change to `partial` when the browser reads it (build step 4).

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

## Rules for a new job type

1. Write `queued` before the queue send. Write `running` with `processedItems` after each chunk.
2. Make each chunk safe to repeat. After a redelivery, continue from `processedItems`.
3. End with one terminal write. Write `errorCode`, not only free text.
4. Add the verb and noun to `_JOB_ACTIVE_WORDING` in `app.py`.
