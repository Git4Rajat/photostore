# Carry-forward baseline for wave clustering — design

Status: **implemented behind `WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED` (default false)** — see §11 for what
shipped, what differs from this design and how to measure it. #419 (the writer-side exemption) and #416 (the shadow check)
are merged, both default off. Updated 2026-12-04 with the mutation-hook audit (#417): see §2a. Context: forenklad2 1 TB run, 1–3 Dec 2026. Follows the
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

## 2a. Prerequisites found by the audit (#417)

The design above assumed the token only moves when assigned-face state moves. The audit showed it
does not today: the vision worker's conditional and batched face writes publish a source revision
twice per write, so the token changes on every upload batch and the artifact would nearly always
miss in the upload-driven case. Changes this design now depends on:

| Need | Where | Status |
|---|---|---|
| Unowned-only face writes must not publish a revision | #419, `LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT` / `libraryRevisionUnownedFaceWritesExempt` | PR open, default off; **required**, needs an infra redeploy to enable |
| Evidence that the token holds up in practice (`match` rate, `token_changed` rate) | #416 shadow check | PR open, default off |
| Artifact validity beyond the token (policy fingerprint) | §3, §4 | new in this design |
| Artifact lifecycle (clean, delete, export, re-created library) | §3a | new in this design |

Remaining under-invalidation case: an `upsert_entity`/`create_entity` of an unowned-looking entity
onto an *existing assigned* face is still exempt by the old inline rule (the wrapper has no
previous row). Shadow mode would surface it as `candidates_differing`; if it does, tighten that rule
before enabling carry-forward.

## 3. Baseline artifact

Directory on the existing checkpoint share, per library and generation (the share already hosts
`wave-journals` and `faiss-checkpoints`, 100 GiB quota):
- `baseline.sqlite3`: slim `candidates(face, personId, tier, embeddingVersion)` and `people` rows.
  Candidate embeddings are **not** stored here: `valid()` and `choose_person` need only the
  fields above, and the vectors live in the runtime checkpoint. This removes the largest part of
  today's workspace size.
- `runtime/`: `LiveFaceIndex.save_checkpoint` (existing, validated by `source_revision`).
- `MANIFEST`: `{token: [source_revision, assignment_revision], policy, faceCount, personCount,
  sqliteSha256, runtimeRevision, endChain, waveId}` published last by atomic rename, so a partial
  save is never read. Keep the current and previous generation (`cleanup_checkpoints` already does
  this for the resume runtime).

Written at wave completion from state already in memory/on local disk (the workspace and runtime
after the final `_replay`), after the final assignment write and before releasing the lease.

### 3a. Policy fingerprint (audit A3)

The baseline is also a function of code and configuration that never touch the lease, so the token
alone cannot prove it. `policy` is a digest over:
- the deployment id (`UPLOAD_WAVE_DEPLOYMENT_ID`, the backend image digest), which covers the
  eligibility and tier/version code (`_face_is_clusterable`, `_face_embedding_allowed_for_clustering`,
  `_face_alignment_tier`, `_face_embedding_version`);
- the settings those functions read: `SUSPICIOUS_FACE_CONFIDENCE`, `FACE_CLUSTER_EMBEDDING_VERSION`,
  `FACE_CLUSTER_EMBEDDING_DIMENSIONS` and the legacy-aligned version settings;
- the matcher settings already in the wave binding (threshold, margin, candidates, nprobe, delta
  limit, index config), so the artifact and the header cannot disagree;
- a constant `BASELINE_FORMAT` bumped whenever the artifact layout changes.

Any difference is a miss and a full capture. The cost is one full capture after each deploy, which
is acceptable and is the safe behaviour (a deploy that changes eligibility must not reuse an old
baseline). The fingerprint is computed from one helper shared by the writer and the checker so the
two cannot drift.

### 3b. Lifecycle (audit A4)

Library clean (`library_clean.py` phase 5) removes the source-revision blob but nothing on the
checkpoint share, so a cleaned and repopulated library would meet its previous incarnation's files
(the same applies to FAISS checkpoints and wave journals today; baseline-shadow records too).
Requirements:
- Directory `<share>/wave-baselines/<sha256(library)>/<generation>/`; `generation` is a random id
  stored in the manifest and rotated whenever the library is cleaned or re-created, so an old
  directory can never validate even if its token collides.
- Clean, library delete and export/offboarding delete the library's whole baseline directory (and
  any `baseline-shadow` record) as an explicit cleanup step, not as a side effect of other prefixes;
  add it to the clean manifest next to `people_embedding_index` and give it a test.
- Garbage collection of generations other than the current and previous one, using the existing
  `cleanup_checkpoints` retention.

## 4. New wave start

1. Under `_assignment_lock`, read the artifact `MANIFEST` and the lease's `checkpoint_revision`.
2. Token equal, `policy` equal to the fingerprint computed now (§3a), integrity checks pass
   (SHA-256 of `baseline.sqlite3`, checkpoint validation):
   copy the artifact to local disk (or reuse the copy cached by a previous slice on this replica),
   `restore_checkpoint` the runtime, and build the **wave header** from a binding that references the
   artifact instead of listing baseline rows (§5). Only the wave's inputs are read and frozen, as now.
3. Token or policy differs, artifact missing, corrupt or incompatible: today's full capture, unchanged. After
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
- **Hooks that do not publish a revision.** Audited in #417: person and face writes through the
  wrapped clients, curation and deletes all publish; the assigner and wave path publish
  `assignment_revision` first. The exceptions found were over-invalidation (upload face batches, fixed
  behind a flag in #419), an under-invalidation case for unowned-looking upserts onto assigned faces
  (§2a), embeddings written outside the hook (covered only when the paired face write publishes, which
  #419 makes depend on the previous row being unowned) and policy that the token does not cover
  (§3a). Not hookable: manual Table edits and external scripts, which the periodic forced full
  capture and the shadow check bound.
- **Stale source revision at wave end.** The lease reads `source_revision` once at acquisition, so a
  foreground edit during a wave leaves the artifact with the old value and the next wave sees
  `token_changed`: conservative, never unsafe.
- **Artifact written, wave later fails or is retried.** The artifact describes a wave end state, so
  it is only published after the wave's completion record. A retried wave re-derives from its own
  journal; the old artifact's token no longer matches once that wave wrote anything.
- **Concurrent waves/libraries.** Same lease and process lock as today; artifacts are per library.
- **Corrupt or partial share state.** Atomic `MANIFEST` rename plus checksums; any failure is a
  cache miss, not an error, except lease/ownership failures which propagate as today.

## 8. Rollout and verification

- Order: (1) enable the #419 exemption on a test environment; (2) enable the #416 shadow check there
  and read `cluster_baseline_shadow` across many waves with curation and foreground edits: the
  `token_changed` rate must be low during uploads and every `match` must really match, with zero
  `mismatch`; (3) implement the artifact with §3a and §3b; (4) only then enable
  `WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED` (default false). #416 already is the shadow mode:
  it records the end-state fingerprint with the token and compares the next full capture, so no
  second shadow implementation is needed; extend it to record the §3a `policy` so a policy-only
  difference is reported as its own outcome.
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
2. ~~Audit that every mutation path publishes `mark_library_changed`.~~ Done in #417; remaining
   items are in §2a (unowned-looking upsert onto an assigned face) and §3b.
3. Whether FAISS `restore_checkpoint` plus delta replay is faster than today's `runtime.build`
   at this scale (the legacy live path logs `faiss checkpoint restored … elapsed_ms`; not yet
   measured for wave runtimes).
4. Incremental repair for a stale token (change feed from face/person ETags) is a possible phase 2;
   this design deliberately takes the all-or-nothing fallback first.
5. The index stage has the same shape (`publish:search` 15 → 102 s, `publish:sort` 7 → 56 s per wave
   over the run) and needs its own delta design; out of scope here.
6. The `generation` rotation in §3b needs a place to live that clean and re-creation both touch; the
   lock-blob state already has a `generation`, but whether it survives a clean has not been checked.
   If it does not rotate, use an explicit field written by the clean flow.
7. How many full captures the policy fingerprint causes in practice (one per deploy per library) and
   whether that is acceptable for libraries large enough for a capture to take minutes.

## 11. Implementation (2026-12-05) and measurement plan

**Shipped** (`backend/wave_baseline.py`, `wave_assignment.py`): binding algorithm
`canonical-faiss-v3-baseline-ref`, artifact on the checkpoint share under `wave-baselines/<sha256(library)>/gen-*`
(slim `baseline.sqlite3` without vectors + native FAISS checkpoint + manifest, published last by renaming
`MANIFEST.json`; current and previous generation kept), policy fingerprint (§3a), full-capture fallback on every miss,
and resume of a carried wave as artifact + journal replay (no `resume_save`/`resume_restore`; the journal holds only
the wave's inputs, orphan people, decisions and a `slicetoken!*` row per yielded slice).

**Differences from the design above**
- *Slice chain instead of the stale-token argument.* A wave's lease token is re-read at every slice, so an edit made
  between slices would have been published as part of the end state. Each yielded slice now records the token it ended
  with; a slice that starts from a different token (foreign edit, or a crash after the first write) marks the wave
  tainted and its end state is **not** published (`cluster_baseline_saved skipped=library_changed_between_slices`).
- *Lifecycle.* An artifact is only used when its token's source revision is non-empty, which a library clean resets
  (the source-revision blob is deleted); a repopulated library gets a fresh random source revision, so a cleaned library
  never matches its previous incarnation. Library clean (phase 5, `library_clean.ShareState`) also deletes
  `wave-baselines/<sha>/`, `baseline-shadow/<sha>.json.gz` and the legacy `<sha>/` FAISS checkpoint directory from the share
  (core mounts the same share at `/mnt/photostore/shared`; root found from `PEOPLE_FAISS_CHECKPOINT_DIR`, else the parent of
  `INDEX_DISK_CACHE_DIR`; skipped where it is not mounted; symlinks are unlinked, never followed). Wave journals are keyed
  by wave id, not library, so they are not covered. Generation rotation (open question 6) is not needed and was not built.
- *Forced full capture.* A baseline is rebuilt from the tables after 50 consecutive carried waves or 24 h
  (`cluster_baseline outcome=refresh_due`); constants in `wave_baseline.py`, no new setting.
- *Shadow.* `WAVE_CLUSTER_BASELINE_SHADOW_ENABLED` still works on full captures and is skipped on carried waves.
- *In-flight carried waves* resume against exactly the artifact sha they froze; if that file is gone the wave fails
  with `Frozen wave baseline is unavailable` rather than re-capturing (its decisions depended on the old baseline).
- *Not implemented:* the page-batched apply (`clustering-page-batched-apply-design.md`). Per-face `assignment_persistence`
  is untouched; its estimated prize was 2.0–2.3k s of 20.4k s (~12%).

**Enabling (🔴 infra/template redeploy, ask first, never during active uploads).** Both are template parameters, so a
redeploy of `deploy/azuredeploy.json` is required: `libraryRevisionUnownedFaceWritesExempt=true` (#419; without it every
upload batch moves the token and the artifact never hits) and `waveClusterBaselineCarryForwardEnabled=true`. The code
default is false, so deploying the new template/image without changing the parameters changes nothing.

**Telemetry added:** `cluster_baseline` (`outcome`: `carried`, `no_artifact`, `token_changed`, `policy_changed`,
`corrupt`, `runtime_unavailable`, `no_share`), `cluster_baseline_saved` (faces/people, `skipped`, `error`), and
`cluster_wave_phase` phases `baseline_open`, `baseline_stage`, `baseline_save`.

**Measurement plan — 400-file wave on a ~60k-photo library** (use the live environment the user names; not forenklad2).
1. Run one wave with the flag off as the control (or reuse wave C/D: cluster 127–131 s, `snapshot_prepare` 102–105 s,
   `journal_write` 40 s, matching 0.7 s). Enable the flag; the first wave after enabling is a full capture
   (`no_artifact`) and publishes the artifact. Wait for it before measuring.
2. Upload a 400-file set and let the wave finish with no foreground edits. Expect `cluster_baseline outcome=carried`.
3. Compare phases for the exact wave:

```kusto
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(6h)
| parse Log_s with * 'processing telemetry ' j
| extend d = parse_json(j)
| where tostring(d.event) in ("cluster_wave_phase", "cluster_wave_summary", "cluster_baseline", "cluster_baseline_saved")
| where tostring(d.wave_id) == "<WAVE_ID>"
| project TimeGenerated, event=tostring(d.event), phase=tostring(d.phase), outcome=tostring(d.outcome),
          seconds=todouble(d.milliseconds)/1000.0, calls=tolong(d.storage_calls), skipped=tostring(d.skipped)
| order by TimeGenerated asc
```
   (Adjust the `parse` line to the log format the other queries in `docs/upload-diagnostics.md` use if it differs.)
4. Pass criteria: `snapshot_prepare` < ~10 s and flat across waves as the library grows (was 22 → 113 s); `journal_open`,
   `resume_restore`, `resume_save`, `journal_write` and `runtime_build` per wave independent of library size;
   `baseline_open` is the new O(library) cost — report it (artifact copy + runtime restore) and judge it against the
   saved `snapshot_prepare`; decisions identical (`cluster_baseline_saved` shows faces/people growing by exactly the
   wave's new faces). Then repeat with (a) a rename or reject of a face between waves → expect `token_changed` and one
   full capture, and (b) a deploy → `policy_changed`.
5. Watch for `error=true` on `cluster_baseline_saved` (share write problems) and for `cluster_baseline` outcomes other than
   `carried` during an upload-only sequence: a high `token_changed` rate means something still publishes revisions
   during uploads (see #416 shadow data, §2a).
