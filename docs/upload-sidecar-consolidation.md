# Upload sidecar consolidation: design and recommendation

Status: proposal, 2026-12-01. No code changed. Recommendation: do not pack the sidecar blobs; see "Recommendation".

## Question

Each uploaded photo writes its original plus up to three small sidecar blobs from the browser:

| Sidecar | Blob name (thumbnails container) | Size | Written by |
|---|---|---|---|
| thumbnail | `<physical>` | about 2-3 KB | browser PUT |
| preview | `preview/<physical>.jpg` | about 90-120 KB | browser PUT |
| metadata packet | `metadata/<physical>.bin` | about 2-4 KB (JPEG), up to 8 MiB | browser PUT, qualified families only |

Cross-origin PUTs to Blob need a CORS preflight each, and the preflight cache cannot help because every SAS URL is unique. After the dynamic block size change (PR #373) a 30 MB photo on a fast link is one Put Blob for the original, so the sidecars are three of the four writes and three of the four preflights. Can the sidecars be consolidated to cut storage transactions and browser requests?

## Measured per-photo requests (browser to Blob)

Measured 2026-12-01 with 28.6 MB photos through headless Chromium, upload app on one replica. Counts are PUTs; each also has a preflight.

| Case | Original | Sidecars | PUTs per photo | With preflights |
|---|---|---|---|---|
| Fixed 8 MB blocks (before #373) | 4 PutBlock + 1 Put Block List | 3 | 8 | 16 |
| Single put (fast link, after #373) | 1 | 3 | 4 | 8 |
| Slow link (4-8 MB blocks, after #373) | 4-8 PutBlock + 1 list | 3 | 8-12 | 16-24 |

Harness counts of "putblob" before 2026-12-01 included gallery GETs and are not used here.

## Constraints found in the code

1. **The browser reads thumbnails and previews directly from Blob.** `/api/photos/media-token` (backend/routes/photos.py) returns a container-scoped read SAS, and the browser builds `{baseUrl}/{blobName}?{sas}` for each tile and preview (`frontend/src/services/mediaToken.ts`). These are plain `<img src>` loads. A single blob holding several assets cannot be used by `<img src>`; the gallery would have to fetch byte ranges and build object URLs for every tile, or go through a proxy that costs a backend call per photo and removes the "no per-photo signing, no backend call" property the media token exists to provide.
2. **Many components address the blobs by name.** About 22 references to the thumbnails container across 10 backend files and 42 references to `preview/` (storage_utils.py, app.py, processing_artifacts.py, processing_cleanup.py, upload_metadata.py, video_metadata.py, routes/photos.py, routes/public.py, routes/people.py, routes/upload.py), plus versioned `derived/v1/...` names resolved from the sort index.
3. **The packet is not a gallery asset.** It is read only by the EXIF worker and was added to avoid downloading the (now 30 MB) original, so for large photos it saves far more bandwidth than it costs in requests.
4. **Existing libraries.** Every stored photo already has its blobs under the current names. Any new layout needs a read fallback for all of them, or a migration.

## Options

### A. One stored blob per photo (thumbnail + preview + packet)

Saves 2 of 4 PUTs and 2 of 4 preflights on a fast link. Blocked by constraint 1: it breaks direct `<img src>` reads. Making it work means range fetches in the gallery (a fetch per tile instead of an image load, no browser image cache keyed by URL) or a per-photo proxy. Touches every reader in constraint 2 and needs the dual-read fallback from constraint 4. Highest risk, and it puts the hottest path in the product (gallery tiles) at risk to save a small cost.

### B. Bundle upload, then the server splits it into the three blobs

One browser PUT and one preflight instead of three, but the server must read the bundle and write three blobs and delete the bundle. Storage account transactions go up (about 5 server operations replace 2 browser ones), and the finalize path gets an extra read and writes on a replica that is already saturated at about 14-21k photos/hour. Rejected.

### C. Drop the thumbnail upload; the server makes it from the preview

Saves 1 PUT and 1 preflight per photo from the browser. The server then reads the preview and writes the thumbnail (one read, one write), so account-wide transactions drop by about one per photo at the cost of server CPU on the upload replica and a new window in which tiles have no thumbnail yet. Not worth it.

### D. Skip sidecars selectively

The metadata packet is only produced for qualified families already. Previews could be skipped for photos that already are small enough to serve as their own preview (the pass-through path exists for JPEGs). Small gain, already partly done; needs its own measurement before changing.

### E. Avoid the preflight

A PUT is never a CORS "simple" request, and the preflight cache is keyed by full URL, so unique SAS URLs defeat it. A same-origin path (a proxy for writes) would remove preflights but routes bytes through a small replica. Rejected, same reason as before: the direct-to-blob design is why one upload replica can serve over 1 Gbit/s of aggregate uploads.

### F. Leave as is

## What the saving is worth

Approximate, from public Azure list prices for Hot LRS; confirm against Cost Management for the subscription before relying on it. Write operations are in the region of USD 0.065 per 10,000 and "other" operations (which include preflights) in the region of USD 0.005 per 10,000. For one million photos:

- 3 sidecar writes each = 3 million writes, about USD 20.
- 4 preflights each = 4 million other operations, about USD 2.

Option A would save at most about half of that, roughly USD 10 per million photos. Storage capacity and egress for 30 MB originals (about 30 TB per million photos) dominate by orders of magnitude, so this is not where cost is.

Request count still matters for latency (each request is a round trip) and for the browser's six-connection limit, but the sidecars are tiny and run in parallel with the original's transfer, so on the measured links they did not limit upload speed.

## Recommendation

Do not consolidate the sidecars. The only option that saves meaningfully (A) conflicts with how the gallery reads images, and the savings are about USD 10 per million photos plus a few round trips that already overlap the original's transfer.

If request volume still needs to come down, in order of value:

1. Confirm what is actually billed: group the storage account's transactions by API name in Cost Management for a week of real uploads, and check whether preflights (`BlobPreflightRequest`) are billed at all in this subscription.
2. Measure option D on real photos (how often a preview or packet is redundant) before changing anything.
3. Revisit A only together with a gallery change that already needs ranged reads, for example a tile-sheet format; do not do it for upload savings alone.

## Not verified

- Azure prices above are from memory of list prices, not this subscription's invoice.
- Whether preflights are billed here.
- Real-device behavior; all request counts came from headless Chromium.
