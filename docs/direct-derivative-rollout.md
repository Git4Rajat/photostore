# Direct derivative upload: rollout checklist

Design and risks: `docs/direct-derivative-upload.md`. Nothing here is done yet; the switch is off everywhere.

## Audit result (code on main, 2026-12-07)

The design's rollout list is complete. Checked against code:

- **Template**: `directDerivativeUploadEnabled` (default `false`) is in `deploy/main.bicep`, `deploy/resources.bicep` and `deploy/azuredeploy.json`, and feeds `IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED` in the shared app env list (`resources.bicep`).
- **Browser**: `frontend/src/services/uploadPreparationPipeline.ts` PUTs with `If-None-Match: *` when init returned `derivativeId`, treats 409/412 as success only on attempt 2+, and echoes `derivativeId` in `clientProcessing.<kind>`.
- **Older browser**: ignores `derivativeId`, sends no echo; `_client_derivative_id` returns `''`, finalize verifies the (empty) legacy names and the server generates derivatives. Slower, correct.
- **Storage CORS** allows any request header (`allowedHeaders: *`), so `If-None-Match` is not blocked.
- **No service worker** caches the app bundle (`frontend/public/download-sw.js` only handles downloads), so a deployed web app reaches browsers on the next page load.
- **Switch off later** never strands rows: serving/promotion key off the row's `derivativeId`.

Gaps found (none in code; all are things to do or know):

1. The create-only claim is unverified on real Azure. `backend/scripts/verify_create_only_sas.py` closes it (step 2).
2. The design says "deploy the web app first" but nothing records whether the live web image already contains #438 (merged 2026-12-05). Check it (step 1), do not assume.
3. Flipping the env var creates a new revision of every app that carries it, which aborts in-flight browser uploads. Do it with no upload running.
4. Known unfixed edge: `routes/people.py` `_crop_from_thumbnail` last-resort fallback finds nothing for direct photos (rare; see design doc).

## Steps, in order

1. **Web app first.** Confirm the live web (frontend) image was built from a commit at or after #438 (`69abfbee`) and that `uploadPreparationPipeline.ts` in it sends `derivativeId`. If not, deploy the web app image first. No switch change yet.
2. **Verify create-only on a NON-live account** (user supplies it; never keepsake):
   ```bash
   az login
   python backend/scripts/verify_create_only_sas.py --account <non-live-account> --never-account <live-account>
   ```
   Needs `azure-storage-blob`, `azure-identity`, `requests` and a signed-in identity with "Storage Blob Data Contributor" on that account (the delegation key needs it). It creates one `sascheck-<random>` container, runs 3 PUTs plus a control PUT, deletes the container. Pass = exit 0 and `PASS`. Any FAIL means stop: do not enable.
3. **Pick a quiet moment**: no upload wave running, no user mid-upload.
4. **🔴 Infra (template) redeploy: set `directDerivativeUploadEnabled=true`.** This is a template deployment, not an image roll; it creates a new revision of the apps, which aborts in-flight browser uploads. Needs the user's explicit go-ahead; no agent deploys it. Use the same deploy path and parameters as the last live deploy, changing only this one parameter.
5. **Confirm the switch took effect**: the upload app's env shows `IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED=true`, and a fresh `/upload/init` for a photo returns `derivativeId` with thumbnail/preview URLs under `derived/v1/<sha256(library)>/`.
6. **Upload a small batch (about 20 photos, not videos)** and check the effect below before a large wave.

## Confirming the effect

Per photo the direct path writes 2 blobs (browser) instead of 4 (browser + server copy). Expect about **2 fewer PutBlob per photo**: the account-wide baseline of 7.79 blob write ops per photo should fall to about 5.79 (an extrapolation from the Azurite harness, not yet measured on Azure).

- Azure Monitor, storage account, metric **Transactions**, split by **API name**, filter `PutBlob`; divide by photos uploaded in the same window. Compare with the same measure on a pre-switch upload of similar photos (same size class, no videos).
- Functional checks on the batch: every tile and preview renders; no photo sits in preview/thumbnail `pending`; no 403/412 in the browser console beyond a retried PUT.
- GetBlob will NOT fall (finalize and promotion each still read the blob).
- A rollback is the same parameter set back to `false` (🔴 another template redeploy); existing direct rows keep working.
