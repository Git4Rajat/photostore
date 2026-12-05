# Coalescing upload waves (design note)

Status: implemented behind `WAVE_COALESCE_*` (defaults on). Author context: 1 TB cost test, 2026-12-01/02.

## Problem

Every wave pays an O(library) toll in cluster (`snapshot_prepare` 22 → 113 s) and index (`publish:search`
15 → 102 s) however few files it holds. The 1 TB run (58.5k files, 74 browser chunks of 800) produced one
wave per chunk, i.e. ~790 files/wave, plus slicing (147 cluster attempts / 219 slices, 251 index waves).
Cost per file ≈ wave cost / files per wave, so fewer, larger waves cut the toll directly.

## Why chunks never merged

`ShadowWaves.close()` detaches `collectingWaveId` for live-protocol libraries the moment the last open session
closes ("intake is sealed before Vision is released") and releases Vision at once. The next chunk's
`open_session` therefore always starts a successor, even if the predecessor has not started Vision (it waits
in `waiting_predecessor`, or Vision is cold-starting; model warm-up alone was 6–38 min on forenklad2).
`docs/indexing-clustering-target-state.md` already describes the intended behaviour (a chain is one wave, a
reopen before Vision invalidates the old release by intake epoch); the live path did not do it.

## Change (smallest that coalesces)

1. **Stay joinable after close.** For live libraries `close()` keeps `collectingWaveId` and marks the wave
   `coalesced`, with `firstClosedAt` (first close of the chain) and `releaseAfter = close + hold`.
2. **Hold Vision release.** `dispatch_outbox` requests the Vision work with `delay = releaseAfter - now`; the
   wake goes through the existing visible-only deferred queue (no replica kept up, no new timer/poller/queue).
3. **Join rule** (`open_session`). A new session joins a coalesced wave while it is `collecting`,
   `waiting_predecessor` or `processing_pending` (Vision has not claimed it; `evaluate` moves it to
   `processing`), the wave has `< WAVE_COALESCE_MAX_FILES` members, and `now - firstClosedAt <
   WAVE_COALESCE_MAX_SECONDS`. A wave with an open session always takes overlapping sessions. Otherwise a
   successor is started exactly as before.
4. Rejoining reuses the existing reopen path: `intakeEpoch + 1`, `visionPendingKey` cleared, so the already
   queued delayed release is ineligible (`claim_release` returns "obsolete", tolerated by design) and the
   next close creates a new outbox/scope.

Settings (all roles, bicep + `azuredeploy.json`; defaults equal the code defaults so a template deploy alone
changes nothing; `WAVE_COALESCE_HOLD_SECONDS=0` restores one wave per closed intake):

| Setting | Default | Meaning |
| --- | --- | --- |
| `WAVE_COALESCE_HOLD_SECONDS` | 90 | quiet period before Vision release; 0 disables coalescing |
| `WAVE_COALESCE_MAX_FILES` | 4000 | wave seals at this many accepted files |
| `WAVE_COALESCE_MAX_SECONDS` | 900 | chain stops joining 15 min after its first close; also caps `releaseAfter` |

## Resilience

- No new timer, queue or poller: the hold is a `notBefore` on the existing work row plus a delayed message.
  A lost delayed wake is repaired by the existing `recover_releases`/`sweep_library` (same eligibility checks).
- A wave never waits beyond `firstClosedAt + max_seconds` for Vision; a chunk that takes longer than the cap
  seals the wave at its own close (`releaseAfter = 0`).
- A wave that Vision has claimed is never reopened; later selections go to a successor.
- Stuck-wave alert "visionPending unsent for 5 min" stays quiet: the hold (90 s) is below it.
- Not changed: stale-session fencing, abandonment, no-work fast paths (they act on the same wave states).

## Latency trade-off (numbers)

- Single selection: Vision starts ≤ 90 s later than before. Observed Vision cold start was 6–38 min, so this
  is +4 % to +25 % on the end-to-end time to "People/search ready".
- Chain (1 TB cadence: ~7 min per 800-file chunk, chunks back to back): a wave takes chunks closing at
  0, 7, 14 min (join cut-off 15 min), so ~3 chunks / ~2,400 files per wave: 74 waves → ~25. The first
  chunk's files wait up to ~15 min + 90 s longer for Vision/People/search; the last chunk waits 90 s.
  Gallery thumbnails are not delayed (they are written at upload).
- Worst case is bounded: 900 s + 90 s extra for any file, 4000 files per wave.

Expected cost effect (not measured): cluster+index was 12.4 EUR / 58.5k files; if the per-wave setup share is
the ~35 % + ~50 % seen in the phase breakdowns, 3x fewer waves saves roughly a half of that (~0.1 EUR/1k of
0.525). This alone does not reach 0.05 EUR/1k; raising `WAVE_COALESCE_MAX_SECONDS` (e.g. 3600 → ~8 chunks,
up to 1 h extra latency for early files) scales the saving, and wave-cost fixes (carry-forward baseline,
incremental publish) multiply with it.

## Not addressed

Cluster slicing (219 slices for 147 attempts), the 251 index waves vs 74 vision waves (post-wave
`index_build` jobs and deferred hops), and Vision cold start are separate levers.

## Rollout

🔴 **Needs an infra/template redeploy** to set the three env vars explicitly — but defaults are in code, so
a plain image deploy already enables coalescing at 90/4000/900. Do not deploy during active uploads
(a revision roll aborts in-flight browser sessions). Kill switch: `waveCoalesceHoldSeconds=0`.
