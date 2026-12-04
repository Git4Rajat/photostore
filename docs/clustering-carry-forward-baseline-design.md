# Carry-forward baseline for wave clustering — design

Status: proposal, not implemented. Context: forenklad2 1 TB run, 1–3 Dec 2026. Follows the
read-side prefetches (#411, #412) and the page-batched apply design (#413), which concluded that
the per-wave baseline work is the larger lever.

## 1. What is O(library) today

Every cluster wave re-captures the library's assigned-face baseline from scratch, and every slice
re-opens and re-saves it. Cluster-stage phase seconds on the 1 TB run (LAW `cluster_wave_phase`,
147 waves, 219 slices, library growing to ~58k photos):

| Phase | Seconds | CPU seconds | Storage calls | Scales with |
|---|---:|---:|---:|---|
| `snapshot_prepare` (per wave) | 8,909 | 4,305 | 279,656 | library (22 s → 113 s per wave) |
| `journal_open` (per slice) | 2,663 | 2,576 | 585 | journal size = library |
| `resume_restore` (per resumed slice) | 1,568 | 335 | 432 | workspace size = library |
| `resume_save` (per yielded slice) | 816 | 239 | 462 | workspace size = library |
| `runtime_build` (per wave) | 647 | 626 | 2,250 | library |
| `journal_write` (all puts) | 3,537 | 2,420 | 26,392 | mostly baseline rows |
| matching, apply, curation, replay | ~4,300 | | | wave size |

Caveat: `journal_write` may nest inside `snapshot_prepare` (the baseline puts). Disjoint, the
O(library) setup is ~14.6k s (58% of 25.1k phase seconds); if nested, ~11.1k s (44%). Either way it
is the dominant cost, and over half of it is CPU (JSON encode, SHA-256 digests, SQLite inserts), not
storage latency.

Where it comes from (backend/wave_assignment.py `WaveAssignmentJournal.prepare`):
- `_cold_rows(library)` scans every assigned face with its 512-float embedding, then person rows are
  point-read in 14-key queries for each candidate window.
- Each baseline face and every person is frozen into the journal (`baseline!…`, `person!…`) so the
  manifest digest covers them: one `put` (JSON, digest, SQLite insert, file write) per row.
- `_description` walks all rows twice more to compute the manifest chain.
- `runtime.build` trains/builds FAISS over the whole baseline.
- `FileAssignmentJournal.__init__` replays the whole `journal.jsonl` on every slice (`journal_open`),
  and `save`/`restore` back up and copy the full SQLite workspace (candidates carry their
  embeddings as JSON) per slice.

The wave's inputs (its own new faces) are already proportional to the wave, so that part is fine.

## 2. Idea

The end state of wave N *is* the baseline of wave N+1, as long as nothing else changed the
library's assignment state in between. The repo already has a freshness proof for exactly this
question: the live FAISS checkpoint is valid only for `(source_revision, assignment_revision)`
(clustering_lease.py; docs/live-faiss-assignment.md). External curation (rename, reject, merge,
delete) calls `mark_library_changed` to publish a new source revision; any assignment writer
publishes a new assignment revision to the leased lock blob *before* its first Table write
(`begin_assignment`), including writes that fail after committing.

So: at wave completion, publish a **baseline artifact** tagged with the lease's revision token. At
the next wave, if the token read under the library lease equals the artifact's token, the library
baseline is provably what the artifact says, and the scan, person reads, baseline journal puts,
digest walks, FAISS build and journal replay of baseline rows are all skipped. Any mismatch falls
back to today's full capture.

## 3. Baseline artifact

Directory on the existing checkpoint share, per library and generation (the share already hosts
`wave-journals` and `faiss-checkpoints`, 100 GiB quota):
- `baseline.sqlite3`: slim `candidates(face, personId, tier, embeddingVersion)` and `people` rows.
  Candidate embeddings are **not** stored here: `valid()` and `choose_person` need only the
  fields above, and the vectors live in the runtime checkpoint. This removes the largest part of
  today's workspace size.
- `runtime/`: `LiveFaceIndex.save_checkpoint` (existing, validated by `source_revision`).
- `MANIFEST`: `{token: [source_revision, assignment_revision], faceCount, personCount,
  sqliteSha256, runtimeRevision, endChain, waveId}` published last by atomic rename, so a partial
  save is never read. Keep the current and previous generation (`cleanup_checkpoints` already does
  this for the resume runtime).

Written at wave completion from state already in memory/on local disk (the workspace and runtime
after the final `_replay`), after the final assignment write and before releasing the lease.

## 4. New wave start

1. Under `_assignment_lock`, read the artifact `MANIFEST` and the lease's `checkpoint_revision`.
2. Token equal, integrity checks pass (SHA-256 of `baseline.sqlite3`, checkpoint validation):
   copy the artifact to local disk (or reuse the copy cached by a previous slice on this replica),
   `restore_checkpoint` the runtime, and build the **wave header** from a binding that references the
   artifact instead of listing baseline rows (§5). Only the wave's inputs are read and frozen, as now.
3. Token differs, artifact missing, corrupt or incompatible: today's full capture, unchanged. After
   that wave completes, an artifact exists again.
4. A forced full capture every K waves or 24 h (and always when `libraryId` has no artifact)
   as a safety net, in addition to the shadow check in §8.

## 5. Journal and manifest compatibility

- New binding algorithm `canonical-faiss-v3-baseline-ref`. Existing logic keeps an in-flight wave
  in the format it started with (`recorded.binding.algorithm`), and older workers fail closed on an
  unknown algorithm, as they already do for v2.
- The header carries `baseline: {token, artifactSha256, faceCount, personCount}`; the manifest
  chain digest covers that reference plus the input rows, not each baseline row. Integrity of the
  baseline comes from the artifact digest, which is what the per-row digests were protecting.
- Journal rows become `capture`, `input!*`, `manifest`, `decision!*`, `applied!*`, `curation!*`,
  `resume!*`: size proportional to the wave. `journal_open` replay therefore stops scaling with the
  library.

## 6. Slices without full workspace snapshots

Resume today saves/copies the whole workspace and a runtime checkpoint at every yield. With a
baseline artifact the resume state is **artifact + journal decisions**: restore the artifact (cached
locally between slices on the same replica), then replay `decision!0..position` through the existing
`_replay`, which is already the canonical recovery path. The cost is O(decisions so far), a few
hundred upserts, instead of copying and checksumming the library workspace. `resume_save` and
`resume_restore` disappear for v3 waves, and with PR #411's 300 s slice there are fewer slices anyway.
A replica cold start still copies the artifact once per wake (see open questions).

## 7. Correctness argument and failure analysis

- **Freshness.** Equal `(source_revision, assignment_revision)` read under the library lease means
  no curation/mutation hook and no assignment writer has run since the artifact's end state. This is
  the same argument the live FAISS checkpoint already relies on, and the wave path itself calls
  `begin_assignment()` before its first write, so a crashed or partial wave leaves a different token
  and the next wave takes the full path.
- **Hooks that do not publish a revision.** This is the main risk: any foreground path that edits
  face/person assignment state without `mark_library_changed` would make the artifact stale without
  detection. The live checkpoint has the same exposure, so the audit of mutation paths and the
  shadow-verify mode (§8) are the mitigations before enabling.
- **Artifact written, wave later fails or is retried.** The artifact describes a wave end state, so
  it is only published after the wave's completion record. A retried wave re-derives from its own
  journal; the old artifact's token no longer matches once that wave wrote anything.
- **Concurrent waves/libraries.** Same lease and process lock as today; artifacts are per library.
- **Corrupt or partial share state.** Atomic `MANIFEST` rename plus checksums; any failure is a
  cache miss, not an error, except lease/ownership failures which propagate as today.

## 8. Rollout and verification

- Kill switch `WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED` (default false). Shadow mode
  (`…=shadow`): run the full capture as today, additionally compute what the artifact would have
  provided, compare the baseline digests, and emit `cluster_baseline_shadow{match|mismatch}`.
  Enable only after many matching waves on a test environment that includes curation and
  concurrent foreground edits.
- Tests: decision parity with the single-pass oracle for wave N+1 started from an artifact vs from a
  full capture; token-mismatch fallback after each foreground mutation type; crash after
  each save step; corrupt/missing artifact; resume mid-wave via artifact + replay; v3/v2 worker
  compatibility (v2 worker refuses a v3 journal, v3 worker continues a v2 journal);
  slim candidate rows give identical `valid()`/`choose_person` results.
- Live measurement on a like-for-like sequence of waves: `snapshot_prepare`, `journal_open`,
  `resume_*`, `runtime_build` per wave vs library size, which should flatten instead of growing.

## 9. Expected effect

Removes most of the 11–15k phase seconds of O(library) setup, i.e. about 44–58% of cluster phase
time (7 h of the ~15.8 replica-hours observed, so roughly 3–4 replica-hours, ~20–25% of cluster
compute time on this run) and, more importantly, turns per-wave cost from O(library) into
O(wave). Compare the page-batched apply design: ~0.6 replica-hours. It also fixes growth: at 58k
photos a wave costs 113 s of `snapshot_prepare` alone, and would keep growing.

## 10. Open questions

1. Artifact size and cold-start copy time per wake. Rough estimate: vectors 512 × 4 B ≈ 2 KB per
   face (≈ 0.2 GB per 100k faces) plus a slim SQLite; measure on the share before committing to
   copy-per-wake vs reading in place (SQLite must stay local per the existing rule).
2. Audit that every external person/face mutation path publishes `mark_library_changed`
   (app.py:1428/1438 and the curation routes).
3. Whether FAISS `restore_checkpoint` plus delta replay is faster than today's `runtime.build`
   at this scale (the legacy live path logs `faiss checkpoint restored … elapsed_ms`; not yet
   measured for wave runtimes).
4. Incremental repair for a stale token (change feed from face/person ETags) is a possible phase 2;
   this design deliberately takes the all-or-nothing fallback first.
5. The index stage has the same shape (`publish:search` 15 → 102 s, `publish:sort` 7 → 56 s per wave
   over the run) and needs its own delta design; out of scope here.
