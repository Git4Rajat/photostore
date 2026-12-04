# Upload notifications audit

Source: `frontend/src/components/AppServicesProvider.tsx` (line numbers as of 2026-12-03).
Bell rule from the mock-up (`#notifications`): the bell holds only what you'd act on or want to keep; quick confirmations are brief and not saved; in-progress work lives in the widget.

Today every row below is `addNotification`/`updateNotification` = a saved bell entry. Verdict column is the proposal.

## A. One upload, one entry (the good part)

One entry is created at upload start and rewritten through its life (`story` state uploading → paused/failed/cancelled/done). It has a real design (progress bar, Pause/Resume/Discard/Try again).

| Phase | Title today | Problem | Verdict |
|---|---|---|---|
| Start | "Upload started" / "Upload resumed" — "Uploading 120 files with 8 lanes." (3971) | "lanes" is jargon; title says started while the row then renders "Uploading X of Y" | Keep entry; details = nothing (bar says it) |
| Running | "Upload in progress" (3993, 4336, 4484, 4712) | Overridden in render, but raw title leaks in history/other views | Title = "Uploading X of Y" everywhere |
| Transferred | "Upload transferred" — "All bytes transferred. Confirming 3 files in the background." (4825) | "bytes" | "Finishing up — 3 photos left to confirm" |
| Retrying | "Retrying failed files" (4857) | OK but flickers the title | Keep as sub-line, not a title swap |
| Batch gap | "Batch finished, continuing wave" — "…will need reselecting. Starting the next batch now." (4960) | "wave", "batch" are internals; scary line mid-run | Keep "Uploading X of Y"; move reselect to the end summary |
| Paused | "Upload paused" — "30 of 100 added · 70 waiting" (4978) | Good | Keep |
| Failed | "N items didn't upload" (4982) | Good | Keep |
| Stopped | "Upload stopped" (4911, 5019, 5885) | Three variants, no reason | One wording + reason line + Try again |
| Expired | "Upload expired" — raw lease error message (4905, 5013) | Shows `leaseExpiryError.message` verbatim | Plain sentence + Resume |
| Failed hard | "Upload failed" (5034), "Upload could not start" (5907) | Raw error text as details | Plain reason, Try again |
| Done | "N items uploaded" — "They show in Photos once processed." (4050) | Good; matches mock-up | Keep |
| Done, nothing new | "Nothing new to upload" (4052) | Good | Keep, make it a toast not a bell entry |
| Processing | "Processing photos" → "All processed in 4 minutes. 9 people found." (4057, activityNotifications.ts) | Good | Keep |

## B. Pre-upload steps (each is its own bell entry today)

| Notice | Where | Problem | Verdict |
|---|---|---|---|
| "Warming up upload path" / "Upload path ready" — "Backend storage is ready. Starting upload." (5761, 5816) | Starts every upload | Infrastructure talk; never actionable; stacks an extra bell entry per upload | **Drop.** Fold into widget "Getting ready…" |
| "Checking duplicates" — "Hashing 120 selected files before creating the upload manifest." (5605) | Starts every upload | "Hashing", "manifest" | Widget line "Checking for photos you already have… 40/120". Not in bell |
| "Preparing upload" — "Preparing 120 files, 1.2 GB. 8 upload lanes, 4 MB chunks: <reason>." (5827) | Starts every upload | Engineering detail; mutates the dedup entry | **Drop details**; widget "Preparing 120 photos" |
| "No files to upload" — "Skipped 3 known duplicates." (5732) | All duplicates | Fine content | Toast: "Already in your library — nothing to upload" |
| "Duplicate check stopped / failed" (5714, 5723) | Cancel / error | Raw message | Toast (stopped); bell + retry (failed) |
| "Some files were skipped" — couldn't be read in time, iCloud hint (5668) | Unreadable files | Actionable, long | Keep in bell, with file names collapsed ("IMG_0633 and 2 more") |
| "Some files skipped" — server doesn't accept type (4994) | End of upload | Fine | Merge into the done entry as a line, not a separate entry |

## C. Controls and queueing (confirmations — should be toasts)

| Notice | Where | Verdict |
|---|---|---|
| "Pausing upload" — "Finishing the files already uploading, then pausing." (5439) | Pause tapped | Toast "Pausing…" (pending-message rule), then entry becomes Paused |
| "Stopping upload" — "Cancelling active requests and cleaning up…" (5422) | Stop tapped | Toast "Stopping…" |
| "Upload cancelled" — "N files won't be uploaded. M failed and can be retried." (5457, 1494) | After stop | Update the one entry; no new row |
| "Upload queued" — "…from another folder. They'll start automatically…" (5584) | Second selection while busy | Toast |
| "Upload queued" — "…resolve the paused upload (Retry or Discard) to start them." (6201) | Selection while paused | Toast; same title as above, different meaning |
| "Large selection split into batches" — "…batches of up to N…" (6062) | Big selection | **Drop.** Internal; user should not need to know |
| "Large libraries: select in batches" (5982) | Tip | Toast once, dismissible, never saved |
| "Upload already starting" (5566, 5949) | Double tap | Silent no-op or toast |
| "Discarding upload" / "Upload discarded" / "Upload discard failed" / "Still finishing on the server" (5360, 5384, 5399, 5396) | Discard flow | Toast for progress and success; bell only for failure/"still finishing" |
| "Files reselected" / "No paused files matched" / "New files found" (6208, 6211, 6183) | Reselect flow | Toasts; wording about "reattached" is internal |
| "Reselect files" / "Reselect unfinished files" / "Partial retry" / "Retry limit reached" (5291, 5238, 5296, 5315) | Retry paths | Actionable → bell, but one wording ("Select these N photos again") with a Choose button |
| "Some files need reselecting" — lists 10 filenames (6294) | End of wave | Bell, collapse names, Choose button |
| "Selection didn't come through" (6131) | Picker returned nothing | Toast with Try again |
| "Signed out of this upload" (5372) | Session expiry | Bell (actionable: sign in) |
| "Upload cleanup warning" (3864), "Upload stopped; closure pending" (4089) | Cleanup failures | Not user-actionable: log, don't notify |
| "You have a paused upload" confirm dialog (5934) | Start with paused upload | Fine; reads "(Discard on the upload bar)" — bar no longer exists in redesign |

## D. Cross-cutting findings

1. **Every upload creates 3–5 bell entries before a byte moves** (warm-up, duplicate check, preparing, started). They are replaced/updated unevenly, so the bell fills with leftovers like "Upload path ready".
2. **Internal vocabulary** reaches users: lanes, chunks, manifest, hashing, wave, batch, bytes, closure, lease.
3. **Raw error text** is shown for expiry/failure (`leaseExpiryError.message`, `getUploadErrorMessage`).
4. **Same title, different meaning**: "Upload queued" (x2), "Upload stopped" (x3), "Upload cancelled" (x2).
5. **Confirmations are saved** though the mock-up says they shouldn't be; and several lack the pending message ("Pausing…" appears only after the fact).
6. **References to removed UI**: "Discard on the upload bar", "Use Upload to select…".
7. Not covered by the mock-up at all: pre-upload states, retry/reselect, queued, expired, discard. The mock-up only shows "31 items uploaded" and one failed-video entry.

## E. Proposed target

- Bell: ONE entry per upload (Uploading → Paused/Failed/Stopped/Done → Processing → summary), plus separate entries only for things needing action (unreadable files, reselect, signed out).
- Widget (progress surface): all pre-upload states (Getting ready, Checking for photos you already have, Preparing).
- Toast (not saved): pausing/stopping/queued/discarded/reselected/nothing new/tips.
- Dropped: warm-up, batch splitting, cleanup/closure internals.
- One vocabulary: photos, "already in your library", "added", "waiting".

## F. Next step

Draw the upload lifecycle in the mock-up (bell entry in each state, widget pre-upload states, the toast set) before touching code; the code change is then a table of ~35 call sites.
