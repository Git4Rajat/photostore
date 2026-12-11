# Direct derivative upload: the browser writes the final name once

Status: implemented behind `IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED` (default **on** since 2026-12-11; set `false` to turn it off), 2026-12-05.
Motivation and numbers: `docs/blob-write-ops-analysis.md` (branch `docs/blob-write-ops-analysis`): 2.0 of the 7.79 blob write operations per photo are the server re-uploading the browser's thumbnail and preview.

## Before

1. `/upload/init` mints write SAS URLs for `thumbnails/<photo>` and `preview/<photo>.jpg` (and the packet).
2. The browser PUTs the thumbnail and preview there and reports `clientProcessing.{thumbnail,preview}.alreadyUploaded` at finalize. Finalize reads each back (`verify_jpeg`: HEAD + GET).
3. `processing_artifacts.promote_prepared` (wave worker, `qualify_completed_processing`) reads each blob again (GET), then `publish` writes a create-only copy to `derived/v1/<scope>/<key>/<kind>/<sha256>.jpg` (PutBlob) and stores an etag receipt in `thumbnailArtifact` / `previewArtifact`.

The copy exists so a browser SAS can never replace a published derivative: the receipt's blob is one the browser has no URL for.

## After (switch on)

1. Init mints **create-only** SAS URLs (`BlobSasPermissions(create=True)`, no write) at the final names and returns `derivativeId`.
2. The browser PUTs once, with `If-None-Match: *`, and echoes `derivativeId` inside `clientProcessing.<kind>`.
3. Finalize verifies the final blob (same HEAD + GET as today) and stores `derivativeId` on the row. `promote_prepared` reads it (GET), validates, hashes, and records the receipt. **No PutBlob.**

### Naming

`derived/v1/<sha256(library)>/<sha256([library, photo, "direct"])>/<kind>/<derivativeId>.jpg`, with `derivativeId = sha256([library, photo, "direct-id"])[:32]`.

- The folder shape is the existing `derived/v1/<scope>/<key>/<kind>/<x>.jpg`, so the browser's `VERSIONED_THUMB` / `VERSIONED_PREVIEW` parsing, the sort index, and the library-clean prefix (`derived/v1/<sha256(library)>/`) work unchanged. The last segment is a 32-hex id instead of a 64-hex content hash; the sort index already falls back to the full preview name when the preview is not "beside by sha".
- The name cannot include the content hash (unknown at init, the preparation runs after it) or the processing revision (minted at finalize / claim, after init). It is bound to `(library, photo, kind)`; the photo id is a fresh reservation per upload, so one name belongs to one upload.
- The id is derived, not stored. Init issues it, finalize accepts only the exact echo, and abandoned-upload cleanup recomputes the names.
- Receipts carry `derivativeId`. `derivative_blob` accepts a receipt whose blob equals `direct_name(library, photo, kind, derivativeId)` **or** the old `published_name(...)`, so every existing photo keeps working unchanged. No migration, no backfill.

### The immutability invariant

"A browser SAS can never replace a published derivative" holds because:

1. The SAS has `create` and not `write`. Put Blob on an existing blob needs write, so the URL cannot overwrite (the browser also sends `If-None-Match: *`, which only helps honest clients).
2. The SAS expires in `DIRECT_UPLOAD_SAS_MINUTES`, and names are per upload.
3. The receipt pins the ETag read at verification. `verify_receipt` (used by `processing_receipts`) fails on any later change, as it does for v1 receipts today.

**Residual risk, unverified against real Azure:** (1) is the load-bearing claim. Azurite refuses an overwrite through a create-only SAS (403, measured below), and Azure's documented permission model says the same, but this was not run against a real storage account (forenklad2 is frozen). Verify on a non-frozen account before turning the switch on. Between upload and the receipt there is also a window where a holder of the SAS URL could write first with other bytes; the server still validates and hashes whatever it reads, so the worst outcome is a different valid JPEG for the user's own photo.

## Every reader and writer

Writers of derivative blobs
- Browser PUT (`routes/upload.py` init and init-batch → `_direct_derivative_targets`): changed, new SAS.
- `processing_artifacts.publish` (server create-only copy): unchanged for server-made derivatives (preview from RAW, thumbnail fallback, staged claim flow). Not used for direct rows.
- `processing_artifacts.publish_direct`: new, read-only receipt.
- `storage_utils._publish_processing_derivative` / `_verify_direct_derivative`: finalize path; the direct id selects `publish_direct` (fenced) or `verify_jpeg` on the final name (unfenced).
- `app.py` preview cache write (server RAW conversion, legacy name), (the grid image is gone: the thumbnail slot holds the browser's 400 px tile, or the 120 px thumbnail when the tile could not be made).
- Videos and isolated benchmark uploads keep the legacy names (`promote_prepared` skips video; benchmark verification reads legacy names).

Readers of receipts / names
- `processing_artifacts.derivative_blob` (serving: `app._derivative_blob_from_metadata`, `routes/photos.py`, `routes/public.py`, share snapshot, access URLs): accepts direct receipts; with no receipt yet it now returns the direct name for a finalized direct row (`direct_blob`), so tiles do not 404 between finalize and the receipt.
- `validate_receipt` / `verify_receipt`: `processing_completion.validate_intent`, `processing_receipts`, `storage_utils` qualification and sort-index catalog: schema unchanged (extra `derivativeId` field), `blob` check generalized.
- `page_rows._compact_pointers`: rebuilds only v1 names; a direct receipt does not rebuild identically so it is stored verbatim (a few hundred bytes larger per row). No code change.
- `_sort_index_media_names`: uses the full preview name for direct receipts (not beside-by-sha). No change.
- `processing_fence`: `remember_published_derivative` / `check_immutable_source` are called from `publish_direct` exactly as from `publish`; the fence and revision checks are kept.
- `processing_cleanup` (staging names), `library_clean` (`derived/v1/<scope>/` prefix and legacy names): direct names fall under the existing prefix. No change.
- `upload_cleanup`: abandoned reservations now also delete the two final names (recomputed).
- Legacy-name readers that would have missed the new blobs, fixed through `app._preview_read_blob` (final name when the row finalized with one, otherwise the legacy cache name): the wave vision preview loader (`wave_runtime.load_preview`), vision source reads and the share snapshot preview. Without this, vision would have downloaded the original for every direct photo.

Known gap: `routes/people.py` `_crop_from_thumbnail` reads `thumbnails/<physical>` directly as a last-resort fallback when the original cannot be decoded; for direct photos it finds nothing and the crop fails as it does for any photo without a thumbnail. Left alone: rare path, and a fix needs the metadata row there.

## Risks

1. **Create-only SAS semantics on real Azure** (above). Gate for default-on.
2. **Browser PUT retry after a lost response:** the retry gets 409/412; the pipeline treats that as success only on attempt 2 and later, and the server verifies the blob anyway.
3. **Corrupt first write is permanent at that name.** Finalize rejects it (verification fails), preview/thumbnail go to `pending`, and the server generates its own through the normal `publish` path. Same recovery as a bad legacy upload.
4. **Serving between finalize and the receipt** works for full rows (`direct_blob`); the sort index (receipt-only) shows the legacy name until the receipt lands and the index rebuilds, the same as a photo today before its first receipt (placeholder, then image).
5. **Switch off with direct rows present:** serving and promotion key off the row's `derivativeId`, not the switch, so flipping it off stops new direct uploads and never strands existing rows.
6. **Older browser against a switch-on server:** it ignores `derivativeId`, sends no echo, and PUTs to the final-name URL without `If-None-Match`; finalize finds no id and verifies the legacy names, which are empty, so it falls back to the server generating derivatives (slower, correct). Deploy the web app before turning the switch on.
7. **More blob names under `derived/v1/`** than legacy blobs: none. Per photo the direct path creates 2 blobs (browser) instead of 4 (browser + server copy) and leaves no legacy `thumbnails/<photo>` / `preview/<photo>.jpg`.

## Rollout

Deploy the code (switch off: no behaviour change), verify the create-only overwrite refusal on a non-frozen Azure account, then set `directDerivativeUploadEnabled=true`.

**🔴 The new parameter is in `deploy/main.bicep`, `deploy/resources.bicep` and `deploy/azuredeploy.json`; adding it needs an infrastructure (template) redeploy before the switch can be turned on. The default (`false`) matches the code default, so deploying the template alone changes nothing.** No forenklad2 deploy is part of this work.

## Measured effect (local Azurite, `backend/scripts/measure_derivative_write_ops.py`)

Per photo, browser PUTs of original, metadata packet, thumbnail, preview plus the real `promote_prepared` and a receipt verify, 40 photos each way, counted at the HTTP layer:

| | PutBlob | GetBlob |
|---|---|---|
| Switch off (legacy names + server copy) | 6.0 | 4.0 |
| Switch on (final names, receipt only) | 4.0 | 4.0 |

Create-only SAS probe on Azurite: first PUT 201, second PUT 403 with or without `If-None-Match`.

The 2.0 PutBlob saving is exact in this harness. Applying it to the account-wide baseline of 7.79 operations per photo (other terms unchanged) gives **about 5.79**, an extrapolation, not a measurement of forenklad2. GetBlob does not fall: finalize and promotion still each read the blob (a follow-up could drop one read).
