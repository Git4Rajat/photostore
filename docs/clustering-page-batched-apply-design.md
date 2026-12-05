# Page-batched assignment apply — design

Status: implemented behind `WAVE_CLUSTER_PAGE_APPLY_ENABLED` (default off); see §10. Author context: forenklad2 1 TB run analysis, 2026-12-04
(see PRs #411 and #412 for the read-side prefetches that shipped first).

## 1. Problem and measured budget

`run_frozen_assignment` (backend/wave_assignment.py) handles each face as
decide → journal decision (fsync) → curation check → apply (person read, person write,
member create, face write) → journal applied marker (deferred). Per face that is about
5 sequential storage round trips and one fsync.

Cluster stage, 1–3 Dec 2026, 219 slice summaries, ~47.6k faces (LAW `cluster_wave_summary`):

| Cost | Seconds | Share of 20.4k s summary wall |
|---|---:|---:|
| Writes: `photofaces` 487 + other tables (person, member, coverage) 1,077 | ~1,560 | 8% |
| Journal flush (fsync 609 of 965) | 965 | 5% |
| `photofaceembeddings` reads (now prefetched, #412) | 1,052 | 5% |
| `photojobs` receipt reads (snapshot_prepare) | 4,691 | 23% |
| Other table reads (people, guard, eligibility) | 4,079 | 20% |

So the whole write and journal side that this design attacks is about 2.5k s of 20.4k s
(~12%). If it reached a 10x call reduction the cluster stage would shrink by roughly
2.0–2.3k s, which is about 0.6 replica-hours of ~15.8 h over the run. That is the realistic
prize; the snapshot read side is about three times larger (see §9).

## 2. Why batching is not a local change

1. **No cross-table transaction.** Table transactions are per table and partition. Person and
   face rows are in different tables (partition = library); member rows use the person id as
   partition. Only *same-table, same-partition* operations batch: all face updates of a page, all
   person creates of a page.
2. **Decision order.** `_curation_override` raises `Cannot override curation after dependent
   decisions` if decision p+1 is already journaled. A curated override changes p's runtime effect
   (no candidate, no new person), so later decisions that depended on it would be wrong. Today this
   cannot occur because p is decided, checked and applied before p+1 is decided.
3. **Coverage hook.** `_WaveAssignmentCoverage.write` (automatic_index_updates.py) only handles
   `create_entity` (person) and ETag `update_entity` on the face/person clients, on the creating
   thread, up to `2 * page_size` writes per page. `submit_transaction` is `_UNHANDLED`, so a batched
   write would fall back to per-write tracking and lose the page-level reservation that #209/#213
   exist for.
4. **Write-ahead rule.** A decision must be durable before its effects; the face stamp is written
   last and proves prerequisite effects landed.

## 3. Proposed pipeline (one page, default 128 faces)

0. **Prefetch** (done): live faces and embeddings, batched (#411, #412).
1. **Classify.** From the prefetched rows, mark each face *clean* (live source fields,
   `rejected`, `reviewStatus` and `personId` equal the frozen face) or *dirty*. A dirty face, a face
   with an existing decision/applied marker, or `preserved`/`excluded` outcomes go the existing
   serial path. Page order is cut at every dirty face: the run before it is batched, the dirty face
   is processed serially (decide, override, apply), then batching resumes. No decision is ever
   journaled beyond an unresolved dirty face, so rule 2 holds by construction.
2. **Speculative decide, in memory.** Run `_decide` for the clean run, evolving a runtime copy
   exactly as `_replay` would. Nothing is journaled or written yet.
3. **Fresh re-read** of the run's live faces (one batched query, ETags kept). Any face that became
   dirty since classification truncates the run at that face; its tail decisions are discarded and
   the runtime is rebuilt from the workspace (rare path, same call `RebuildNeeded` already uses).
4. **Group-commit the decisions.** Write the run's `decision!{pos}` records with `defer=True`, then
   one `journal.flush()` (one fsync). Journal keys and payloads are unchanged, so no binding or
   algorithm change and older workers still resume these journals.
5. **Apply, coalesced.** Compute per-person final rows in memory by folding memberships in
   position order (`_membership` is append-idempotent; the 60 KiB bound is checked per append).
   Then, in this order:
   - person rows: new persons as create transactions (same table and partition, chunks of ≤100);
     existing persons as one ETag `update_entity` each (one write per *distinct person*, not per
     face);
   - member rows: parallel creates on a small pool. `member_table` is not a coverage source, so
     only the lease/source-change contextvars need `copy_context()` into the workers;
   - face rows last: ETag update transactions grouped ≤100 per transaction.
6. **Applied markers**, deferred, flushed once; `_replay` into workspace/runtime for each face
   (unchanged); progress/coverage close at the page end (unchanged).

Estimated calls per 128-face page with `d` distinct persons: today ≈ 5×128 = 640 and ~128
fsyncs; proposed ≈ 3d + 6 and 1–2 fsyncs. For `d`=20 that is ~66 calls; for an all-new-person
page (`d`=128) it is ~70 person-create/face transactions plus 128 member creates (parallel), i.e.
latency gain but fewer call savings. Like-for-like waves (many faces matching existing people)
benefit most, which is the real-library case.

## 4. Coverage hook changes (required)

Extend `_WaveAssignmentCoverage.write` to accept `submit_transaction` on the face and person
clients when every operation is a create (person) or an ETag update, counts each operation against
`limit`, and keeps the same admission, thread and `wave_owned` checks. Anything else stays
`_UNHANDLED`. Unit-test that a mixed or non-ETag transaction is rejected to the normal path.

## 5. Failure analysis

| Failure point | State left | Recovery |
|---|---|---|
| Crash before step 4 | nothing journaled, nothing written | page redone from scratch |
| Crash after step 4, before/inside step 5 | decisions durable; some person/member rows written; no face stamp for unwritten faces | existing resume: decision exists, applied marker missing, `_apply` is idempotent (stamp last) |
| Some face transactions land, others do not | stamped faces are complete; others retry | same as above |
| ETag conflict on a face write (foreground edit after the step 3 re-read) | decisions for the whole run are journaled; earlier faces stamped | **open problem, see §6** |
| Person ETag conflict | same as a person edited by foreground | attempt fails, retry re-reads; same as today |

## 6. Open problem: edit between re-read and write

If a face becomes curated after step 3, its conditional write fails and, on retry, the curation
check needs an override for position p while decisions after p are already journaled. Today's code
would fail the wave permanently with `Cannot override curation after dependent decisions`.
Today's window is one face's read-to-write (milliseconds); the proposal widens it to one
page's re-read-to-write (tens of milliseconds to ~1 s). Options:

- **A (recommended first step): accept, measure, fail closed.** Keep the kill switch, count
  conflicts as a metric (`cluster_page_conflicts`), and make the failure surface as a wave failure
  with a distinct reason. Probability is one user curating a face during a sub-second window of a
  wave that already contains that face.
- **B: bounded tail replan.** Allow an override with dependents only when no decision after p is
  applied. Needs a journal record that supersedes the unapplied tail (`decisiontail!{p}`), a runtime
  rebuild and a new binding version so older workers fail closed. Larger and riskier; only if A's
  metric shows real conflicts.
- **C: shrink the window** with smaller batches (e.g. 16 faces per sub-page) at the price of less
  coalescing.

## 7. Rollout and verification

- Kill switch `WAVE_CLUSTER_PAGE_APPLY_ENABLED` (default false until validated); serial path stays
  the reference and the fallback for every irregular face.
- Tests: oracle parity against `run_single_pass_reference` for page sizes 1/2/3/128 with coalesced
  people; fault injection after each of steps 4, 5 (person, member, face) with resume parity;
  conflict injection between steps 3 and 5 (expect today's failure class under option A); coverage
  hook limit and rejection tests; 60 KiB membership overflow when many faces fold into one person.
- Live validation only on a like-for-like wave (many faces matching existing people), not a
  new-library wave, by comparing `assignment_persistence`, `journal_write`, call counts per face and
  total stage time against the figures in §1.

## 8. Cost/benefit

Implementation is medium-large (new apply path, hook change, tests, open problem §6) for roughly
2.0–2.3k s per 47.6k faces. On the 1 TB run that is about 0.6 of 15.8 replica-hours, i.e. a few
percent of the cluster bill.

## 9. Recommended order

1. Delta `snapshot_prepare` and wave coalescing: `photojobs` receipt reads (4.7k s) and the
   per-wave re-read that grows with library size are about three times larger and also fix the
   "incremental uploads are not incremental" scaling.
2. Right-size the cluster app (infra): ~45–50% of the remaining compute cost with no code risk.
3. This design, once 1 and 2 show the write side is still a meaningful share.

## 10. Implementation notes (2026-12-05)

Code: `backend/wave_assignment_batch.py` (run decide/apply), `WaveAssignmentJournal.put_many`
(`wave_assignment.py`, `wave_assignment_files.py`), `_WaveAssignmentCoverage` accepting `submit_transaction`
(`automatic_index_updates.py`), tests in `backend/tests/test_wave_assignment_batch.py`.

- **Which pages batch.** A page batches only when the flag is on, it has at least two faces, and its first
  position has no decision yet (decisions are appended in order, so that means none of the page has one). A resumed
  page, and any face whose live row is not exactly the frozen one (source fields, `rejected`, `reviewStatus`,
  `personId`, embedding, genuine ETag), takes the serial path, so §2 rule 2 holds by construction.
- **Re-read.** Design step 3's second read was folded into step 1: the page's live-face read happens once per page,
  right before deciding, so the read-to-write window is the page's journaling plus its writes.
- **Order.** decide + replay in memory, `put_many` decisions (file journal: one fsync; Table journal: transactions of
  up to 98 rows plus the lease guard, 3 MB), person transaction(s) (creates and ETag updates together), member
  creates per person (partition = person), face ETag-update transactions, `put_many` applied markers (deferred).
  Chunks respect 100 operations and ~3 MB. A member-create conflict (a retried page) falls back to the per-row
  existence check, which still refuses a member of another library.
- **Journal compatibility.** Keys, payloads and chain digests are the serial path's; either path resumes the other's
  journal. The Table journal's `prepare` also uses `put_many` for `input!` and `baseline!` rows when the flag is on.
- **Open problem §6 is real, and wider than the race window.** Decisions of a whole page are durable before any of
  its effects, so a face curated while the page's effects are unfinished (including across a crash or revision
  rollout) can no longer be overridden: the retry raises `Cannot override curation after dependent decisions` and the
  wave fails closed with the user's curation intact (tested). `cluster_page_conflicts` counts the ETag-conflict case;
  `cluster_page_runs`, `cluster_page_run_faces` and `cluster_page_serial_faces` show how much of a wave batched.
  Option C (smaller runs) is the lever if this ever shows up; option B stays unbuilt.
- **Call counts (in-memory harness, 128 faces matching two existing people, no foreground activity).**
  Wave table (journal and guard reads/writes): 2,214 serial, 48 batched. Source tables (faces, people, members,
  embeddings): 526 calls serial, 30 batched. The harness guard costs one read per fenced write; production's guard
  (`_execution_check`) costs about three reads plus the lease read, so the production wave-table saving per
  journal write is larger. With the mounted file journal (production) the journal side saves fsyncs, not calls.
