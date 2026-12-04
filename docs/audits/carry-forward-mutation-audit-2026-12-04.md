# Mutation-hook audit for the carry-forward wave baseline — 2026-12-04

Question (docs/clustering-carry-forward-baseline-design.md, open question 2): does every change to
the assigned-face baseline (assigned faces with their embeddings, and people rows) publish the
library revision token `(source_revision, assignment_revision)` that would validate a carried-forward
baseline? Read-only audit of backend code plus a probe of the live hook; nothing deployed.

## Summary

| # | Finding | Kind | Verified |
|---|---|---|---|
| A1 | Vision's face writes (`update_entity`, batched `submit_transaction`) publish a source revision twice per write, so the token changes on every upload batch | **Blocker for usefulness** (over-invalidation) | Probe + test |
| A2 | `face_embeddings` table is not behind the revision hook | Possible under-invalidation | Code only; needs a targeted case |
| A3 | The artifact needs a policy fingerprint (eligibility, tier/version, matcher config, image) beyond the token | Gap in the design | Code |
| A4 | Library clean removes the source-revision blob but not checkpoint-share data | Hygiene | Code |
| A5 | Source revision is read once at lease acquisition | Conservative, no action | Code |
| A6 | Everything else on face/person rows is covered | OK | Probe + code |

## How the hook works

`_InvalidatingTableClient` (app.py:1396) wraps **only** `face_table_client` and `person_table_client`
(app.py:1735–1738). For `upsert_entity`, `delete_entity`, `create_entity`, `update_entity` and
`submit_transaction` it calls `mark_library_changed` before and after the write (each a Blob write
that publishes a fresh UUID), unless the call is an `upsert_entity`/`create_entity` of an unowned,
unrejected, unconfirmed face (app.py:1417–1426: "new unowned upload faces aren't in the live index").
The assigner and the wave path deliberately use the raw clients (`raw()`, app.py:7105) and publish
`assignment_revision` through `begin_assignment()` instead. Partition extraction for transactions
uses the first operation only, which is safe because a Table transaction is single-partition.

Probe (wrapper installed as the module's face client, fake table, counting publishes), now kept as
`backend/tests/test_library_revision_hooks.py`:

| Write | Publishes |
|---|---|
| `upsert_entity` new unowned face | 0 |
| `create_entity` new unowned face | 0 |
| `update_entity` unowned face (REPLACE, ETag) | 2 |
| `submit_transaction` create/update of unowned faces | 2 |
| `upsert_entity` assigned face | 2 |
| `delete_entity` | 2 |

## A1 — upload face writes invalidate the token (blocker)

The vision worker writes faces through `write_artifact` (processing_fence.py:119). With a processing
fence and `IPWORK_FACE_PERSIST_BATCH_ENABLED` (default true, face_write_batch.py:20) it enqueues into a
batch that `flush()` commits with `table.submit_transaction(page)` (face_write_batch.py:112) on the
wrapped client; the non-batched path uses `create_entity` (exempt) or `update_entity` (not exempt).
Both the batch and the update path publish a new source revision before and after.

Consequence: a wave is triggered by uploads whose faces the vision app wrote moments earlier, so the
lease's `source_revision` at the next wave start is never the one the previous wave's artifact
recorded. As designed, the carry-forward artifact would nearly always fall back to a full capture,
in exactly the upload-driven scenario it exists for. (It would help only for waves with no
intervening face writes.) The existing exemption already states the intent ("new unowned faces do not
invalidate the assigned-face index"); it just does not cover the conditional/batched write forms.

Side cost today: two Blob writes per face batch to the people-embedding-index container.

Options, in order of preference:
1. **Exempt at the writer, which knows the previous row.** `write_artifact` and `flush()` already hold
   `previous` (and its ETag). When the previous row has no `personId` and the new row has none (or the
   row is new), and neither is rejected/confirmed, run the write under a context flag the wrapper
   honours (like `unowned_insert`). Assigned or curated faces keep publishing.
2. **Separate token.** Add an `assigned_state_revision` blob bumped only by writes that touch assigned
   state (person rows, any face row with a `personId` before or after, deletes), and key the artifact
   on it instead of `source_revision`. Cleaner semantics, larger change.
3. **Wrapper-only:** exempt a `submit_transaction` whose operations are all `create`. Smallest, but it
   misses REPLACE updates that re-write existing unowned faces (re-processing).

Whatever is chosen also changes live FAISS checkpoint validity (same token), which is the intent but
needs the same review.

## A2 — face embeddings are not behind the hook

`face_embeddings_table_client` is only wrapped for index-coverage tracking (app.py:1722), not for
revisions. Embeddings are written by `_extract_and_store_face_embedding` (storage_utils.py:12826),
always immediately before the face row write, and deleted by `delete_face_embeddings_entry`
(storage_utils.py:12856). The baseline reads them (`_cold_rows` and `_embedding`), so a changed
embedding for an already-assigned face is baseline state. It is covered **only** when the paired face
write publishes. Today that holds except for the exempt `upsert_entity`/`create_entity` forms, so if a
re-detection or re-embedding of an assigned face is written that way with the personId carried by the
existing row (MERGE), the embedding changes with no token change. Whether that path is reachable for
assigned faces needs a targeted case; the shadow check (#416) compares embeddings and would show it as
`candidates_differing`. If A1 option 1 is adopted, the exemption condition must require "previous row
unowned", which closes this.

## A3 — the token does not cover policy

The baseline is also a function of code and configuration that never touch the lease: face
eligibility and tier/version (`_face_is_clusterable`, `_face_embedding_allowed_for_clustering`,
`_face_alignment_tier`, `_face_embedding_version`), `PEOPLE_CLUSTER_*` thresholds and the embedding
version/dimension settings. A deploy that changes any of them changes which faces are candidates while
the token is unchanged. The wave binding already records threshold, margin, candidates, nprobe and the
index config; the artifact manifest must also carry the deployment id (`UPLOAD_WAVE_DEPLOYMENT_ID`,
the image digest) and the eligibility/version settings, and treat any difference as a miss.

## A4 — library clean leaves checkpoint-share data

`library_clean.py:401` deletes the source-revision blob, but nothing removes per-library directories on
the checkpoint share (FAISS checkpoints, `wave-journals`, and the new `baseline-shadow` records or
baseline artifacts). A cleaned library that is repopulated reuses its id, so any artifact must be
deleted by clean, library delete and export-offboarding, and keyed by something that cannot collide
with a previous incarnation (e.g. include the library's creation generation).

## A5 — stale source revision at the end of a wave (safe)

`checkpoint_revision` takes `source_revision` once at lease acquisition and updates only the
assignment half afterwards (clustering_lease.py:258–265). If a foreground edit lands during a wave, the
artifact (and the shadow record) carries the old source revision, the next read sees the new one and
the comparison is `token_changed`. Conservative: it can only cause a fallback.

## A6 — covered paths

Person writes (merge, rename, label, delete, `person_table_client.upsert_entity` /
`delete_entity` in storage_utils), face deletes and curation (reject, review, propagation), and any
write to an assigned face all go through the wrapped clients and publish. The assigner and wave path
publish `assignment_revision` before their first write. Person-members rows are not baseline input
and are intentionally unhooked (they are derived from `faceIds`).

Not audited: external scripts or manual Table edits (cannot be hooked), and `library_utils`
membership/ownership tables (not baseline input).

## Recommendation

Do not start the carry-forward implementation until A1 is resolved: with the current hook the token is
invalidated by the very writes that precede each wave. Sequence: (1) A1 option 1 behind a flag, with
the probe test updated; (2) run the shadow check (#416) on a test environment to measure the real
`token_changed` / `match` / `mismatch` mix, which also answers A2; (3) add the A3 fingerprint and A4
cleanup to the artifact design; (4) then implement the artifact. If A1 proves too invasive, fall back to
the separate-token option 2.
