# Dynamic upload lane controller: plan (draft 2026-12-02)

## Why

Block size adapts (`uploadBlockSize.ts`, PR #373). Lane count does not. `getAdaptiveUploadProfile`
(`browserAiShared.ts`) picks 1 / 3 / 12 / 16 / 20 lanes once, from Network Information API guesses.
`onInitLatencyMs` (`AppServicesProvider.tsx` ~4612) re-derives it once after the first init and can
only add lanes (`laneBudget`, `spawnWorkers`). Nothing ever removes lanes, and nothing watches
throughput, errors or a network change mid-run.

## What the 2026-12-02 evidence says about the gain

- Edge HAR (keepsake, 13:39-13:42 UTC): blob PUTs in flight were exactly 6.0 for the whole run.
  Storage is HTTP/1.1, so the browser caps it at 6 connections per host. Lanes cannot add
  throughput past that for large files.
- Wire rate (5.7 MB/s on en0) was already the link; the test streams I added split it.
- So for 30 MB photos on this link a lane controller adds little upward. Its value is:
  1. **Down:** fewer lanes on a slow or lossy link (less memory held, less resent after resets,
     faster Pause), and recovering after a network change.
  2. **Up for small files:** lanes hide init / preparation / finalize round trips; the static tier
     guesses this from RTT only.
  3. **Slot hygiene:** thumbnails and preflights share the same 6 connections as originals.

Decide before building: if the real goal is MB/s on big files, lanes are not the lever (per-connection
speed, hosts/HTTP2, packing are). Build this only for (1) and (2).

## Design

Controller object `UploadLaneController` in `frontend/src/services/uploadLaneController.ts`,
mirroring `UploadBlockSizer` (pure, unit-testable, no React).

Inputs (reported by the uploader):
- `blockSample(bytes, ms, ok)`: already available at the `uploadBlockSizer.report` sites.
- `fileDone(bytes, wallMs)` and `laneIdleMs` (time a lane waited on init-batch / backlog / dispatch
  gates; spans already exist: `upload.lane.wait.*`).
- Error signals: failed block, 429/503 from upload app, aborted fetches.

State: `target` lanes, `min` 1, `max` = tier ceiling from `getAdaptiveUploadProfile` (never raised
above today's cap).

Decision every window (about 20 s or 8 files, whichever is later):
1. Aggregate goodput `G` = committed bytes / window seconds.
2. **Up** (+1 lane, or x1.5 for small files) if G rose >= 10% over the last window, lanes were
   waiting on server gates (idle share < 15%), no failures, and in-flight PUTs < 6 x blocks.
3. **Hold** if G within +-10%.
4. **Down** (-1 lane, never below 1) if G fell >= 20% after a raise (the raise did not help: undo it),
   or any failure / 503 in the window, or per-connection speed fell by half (network change).
5. Hysteresis: after a down, block raises for 3 windows (like `GROWTH_HOLD_SAMPLES`).
- Large files: cap lanes x blockConcurrency at 6 (`TARGET_CONCURRENT_UPLOAD_BLOCKS`); the controller
  only moves the lane / per-file block split, not the total.

Wiring in `AppServicesProvider.tsx`:
- Replace the one-shot `laneReevaluationDone` block with controller ticks.
- Lanes become removable: a worker checks `controller.target` at the top of its loop and exits when
  `activeWorkers > target` (finishes the current file; no abort). Raises call `spawnWorkers(n)`.
- `currentBlockConcurrency()` reads the live target instead of `laneBudget`.
- Keep `fixed` escape hatch: `uploadLaneMode: 'fixed'` in `appConfig` / runtime config (needs
  bicep + `azuredeploy.json` in the same PR).
- Constrained devices (`isConstrainedUploadDevice()`): keep today's static profile.

## Tests

- Unit: raise on rising goodput, hold on flat, undo a raise that did not help, drop on 503,
  hold-off after drop, never above tier cap, never below 1.
- Simulated link (as in `bw_test.py` harness): 3 / 10 / 50 Mbit, 1% loss, switch mid-run from
  50 to 5 Mbit, small-file batch (RTT bound). Compare total time, resent bytes, peak memory vs static.
- Live: forenklad2 (default env), 984-file run as in the 2026-11-28 baseline.

## Risks

- Noisy goodput on short windows with 30 MB files (one block = seconds): use bytes committed, not
  completions, and a 20 s minimum window.
- Worker exit while holding preparation backlog (`MAX_FILES_AWAITING_PREPARATION`): check the hold.
- Resume / retry pass (`retryLaneCount`) must use the controller's last target.
- A deploy mid-upload aborts sessions: roll out only when no upload is active.

## Open questions

1. Is the target big-file MB/s (then lanes will not help) or small-file speed and graceful slow-link
   behaviour (then this plan applies)?
2. Is a second storage hostname / HTTP2 front end (the real lever above 6 connections) wanted as a
   separate item?
