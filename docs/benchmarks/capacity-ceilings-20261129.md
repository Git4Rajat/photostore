# Capacity ceilings: 200k-photo libraries on one environment (2026-11-29)

Question: how many libraries of up to 200k photos can one environment serve before it breaks?

## Environment and method

- Environment: forenklad2-rg, West Europe. Core ran 5 replicas at 0.5 vCPU each (minReplicas pinned to 5 for the test; the default is 1). Core runs 2 gunicorn workers with 2 threads each.
- Search database cache budget per replica: `SEARCH_DB_MAX_CACHE_MB` = 1200 MB.
- Data: seven metadata-only synthetic libraries (five at 200k, one at 100k, one at 50k), cloned from real rows with `backend/scripts/seed_synthetic_library.py`. No media bytes.
- Load: `docs/benchmarks/capacity-ceilings.k6.js`, open arrival rate, run from an Azure Container Instance in the same region. API only: gallery pages and search.
- A 200k search database is 383 MB on disk (96 MB compressed). A real library costs about 2.5 KB per photo on disk.
- Code: the "before" rows are the code before PR #345. Later rows have #345 (gallery point reads) and #346 (search scoring caches).

## Ceilings

| # | Ceiling | Value | Test | Confidence |
|---|---|---|---|---|
| 1 | One 200k library, first-page gallery only, warm | knee about 16 req/s, saturates about 18 req/s (about 0.137 vCPU-s per request) | ramp 2 to 40 req/s | Medium: single run |
| 2 | One 200k library, mixed (90% gallery, 20% of those deep offsets, 10% search), warm | knee about 6 req/s, saturates about 8.2 req/s; 86% of ramp responses ready | ramp | Medium |
| 3 | Active 200k libraries per core replica (gallery-only traffic, 6 req/s, random library per request, 6 min) | 3 libraries: 98.8% ready, p50 0.25 s. 4 libraries: 92% ready but p50 10 s. 5 libraries: 54% ready, p50 26 s. So about 3 per replica (1200 MB budget / 383 MB each) | rotate, gallery-only | High |
| 3b | Search load | Search is the CPU hog: search.candidates + search.score take about 0.4-0.6 s at p50 and 5-7 s at p95 per query on a 0.5 vCPU replica. At 6 req/s with 10% search, core is CPU-saturated (about 0.5 vCPU on every replica) even with no cache churn. A search-only ramp 1 to 16 req/s on one 200k library failed 72% of requests; the exact knee was not found | mixed rotate, search-only ramp | Medium |
| 3c | With sticky sessions on, one client per library (gallery-only, 5 libraries, 5 replicas) | 0 failures, p50 about 0.19 s at the highest rate tried: 11.8 req/s achieved by only 5 closed-loop clients. The ceiling was not reached; more clients per library are needed | pinned | Medium |
| 4 | Cold load of one 200k database | download p50 2.5 s (max 36 s), unpack p50 4.9 s (p95 10 s); each load peaks at about 430-457 MB RSS | rotate logs, 192 loads | High |
| 5 | Scale-out lag | about 100 s to reach 5 replicas | ramp | Medium |
| 6 | Build time of a 200k database on the single index-worker | 781 s; seeding about 500 rows/s, build about 360 rows/s | seeding and build logs | Medium |

### After PR #350 (search scoring about 2x faster), same tests, 5 core replicas

| Test | Before | After |
|---|---|---|
| Search-only ramp 1 to 16 req/s, one 200k library (10 query words, 45 s window cache per replica) | 28% ready, 72% failed | 95% ready, 4.9% failed; served throughput levels off at about 8.7 req/s; latency starts to climb at about 5-6 req/s offered (p50 0.4 s to 1.7 s, p95 about 5.7 s at saturation) |
| Mixed rotate, 3 libraries, 6 req/s (10% search, 20% of gallery deep offsets) | 20% ready | 32% ready: still above the mixed ceiling of about 6-8 req/s |

At saturation the search spans are: candidates p50 0.4 s, score p50 0.3 s, count p50 0.2 s, and `search.page_metadata` (24 point reads) p50 0.5 s. So per-page point reads now cost as much as scoring. The ten-word query set means the window cache hits about 60% of the time, so diverse queries will be closer to the lower number.

### After PR #352 (lean HTTP point reads), one 200k library, 5 core replicas

Served throughput per minute from the request log during a ramp; the ramps are 6 minutes plus a 1-minute hold.

| Traffic | Before #352 | After #352 | Notes |
|---|---|---|---|
| First-page gallery only | knee about 16, saturates about 18 req/s (about 0.137 vCPU-s per request) | saturates about 32 req/s (about 0.078 vCPU-s per request); p50 0.1 s at 18 req/s, 0.5 s at 30 req/s; 96.6% ready over the whole ramp | +75% |
| Mixed (90% gallery, 20% of those deep offsets, 10% search) | knee about 6, saturates about 8.2 req/s | knee about 8-9, saturates about 12.4 req/s; 97.8% ready over the whole ramp | +50% |
| Search only (10 query words) | saturates about 8.7 req/s | saturates about 9.6 req/s; 100% ready | +10%: search cost is in candidates, scoring and counting, not row reads |

Users at one API call per 10 s per user (planning assumption): gallery-only about 250-320, mixed about 85-125, search-only about 95. Same assumption as before, so only the ratio between rows is solid.

The fast reader fell back to the SDK 22 times in about 25 minutes of load (the warning is logged at most once a minute per process, so the real count is higher). Every one was "Connection reset by peer" on both the first attempt and its retry, and every one began after 21:57, when the first ramp passed 30 req/s and core was saturated. No row was lost. Likely cause: more concurrent connections than the 32 kept idle, so connections are opened and closed constantly under load. Not yet tuned.

### After PRs #354 (fresh-connection retry, pool of 64) and #355 (cheaper search query path), one 200k library, 5 core replicas

Ramps of 6 min plus 1 min hold, served throughput over the last minutes of each ramp.

| Test | After #352 | After #354 + #355 |
|---|---|---|
| First-page gallery, ramp 2 to 45 req/s | saturates about 32 req/s | saturates about 34 req/s; p50 1.2 s over the whole ramp, p95 15 s (overloaded above the knee); 1.4% of requests failed at the 45 req/s top |
| Mixed (10% search, 20% deep offsets), ramp 2 to 20 req/s | saturates about 12.4 req/s | saturates about 14.5 req/s; 100% of responses ready |
| Search-only, ramp 1 to 16 req/s | levels off at about 9.6 req/s | about 14 req/s; p50 0.73 s, p95 8.4 s over the ramp, 100% ready |

"Fast table read fell back" warnings: 0 in the whole run (22 or more in the #352 run). Gunicorn SIGKILLs: 0. Gallery CPU is unchanged, as expected, because #354 only fixes failure handling. The search gain is mostly #355 (no per-query regex compiles, cached word canonicalisation); the digest of scores over all 200k rows is identical to before.

Users at 1 call per 10 s, scaled from these ceilings with the same assumption as before: mixed about 100-145.

### After PR #356 (gallery pages from tile rows in the library database, `GALLERY_PAGES_FROM_DB=true`), one 200k library, 5 core replicas

First-page gallery ramp 2 to 60 req/s over 6 min, then 1 min at 60 (the flag was off for the earlier rows of this table):

| | Flag off (#354/#355) | Flag on |
|---|---|---|
| Throughput | saturates about 34 req/s | reached the offered 60 req/s with 0 failures: ceiling not found |
| Latency over the whole ramp | p50 1.2 s, p95 15 s (overloaded above the knee) | p50 39 ms, p95 308 ms, p99 775 ms |
| Failed or not-ready responses | 1.4% at the top | 0% (14759 of 14759 ready) |

The `list.tile_rows` span (the database read that replaces 24 table reads) was p50 25 ms and p95 283 ms across the run, measured while core was CPU-busy; on an idle replica it takes 1-12 ms. The database file grows by about 1.3 KB per photo. One gunicorn worker was SIGKILLed once near the end of the runs; it was not repeated.

The first attempt at this ramp was invalid: `index-status` reported `ready: true` while the schema-v8 database was still building, so every page was partial. After a schema bump, wait for `indexPartial` to clear before measuring.

Mixed and search-only ramps were not re-run with the flag on: search ranking is unchanged by this PR.

### Cache ceiling after the tile rows (#356, #358), gallery-only rotate, 6 req/s, 6 min, 5 core replicas, flag on

| Libraries rotating | v7 database (383 MB each) | v8 (#356, 740 MB each) | v9 (#358, 500 MB each) |
|---|---|---|---|
| 3 | 98.8% ready, p50 0.25 s | 7.9% ready, 91.6% failed; 179 loads, 6 workers killed | 77.1% ready, p50 19.5 s, 21.8% failed; 291 loads, 7 workers killed |
| 4 | 92% ready, p50 10 s | not measured (setup timed out) | not measured (setup stalled after 66 requests) |
| 5 | 54% ready, p50 26 s | not measured | 8% ready, 89% failed |

The tile rows add 117 MB to a 200k database (383 to 500 MB; 0.6 KB per photo). The per-replica budget is 1200 MB, so two 200k libraries fit (1000 MB) and three (1500 MB) do not, where three fitted before (1150 MB). The ceiling moved from about 3 libraries per replica to about 2. The single-library gallery result is unaffected (60 req/s offered, 0 failures). The 4-library runs did not produce data twice and should be repeated before relying on the 4-library figures.

Ways to get the third library back: raise `SEARCH_DB_MAX_CACHE_MB` (bounded by the replica's ephemeral disk, about 2 GiB), keep the tile rows in a separate file fetched only for gallery pages, or route each library to a fixed replica (sticky sessions already do this for one client per library).

### After PR #360 (search window 1000 instead of 4000), search-only ramp, one 200k library, 5 core replicas

Ramp 1 to 40 req/s (6 min plus 1 min hold). Server-side per-minute figures from the core request logs, because the k6 container log kept only the last lines:

| Offered (approx.) | Served req/s | Server p50 | Server p95 |
|---|---|---|---|
| 3 | 3.1 | 0.33 s | 6.0 s (cold start) |
| 10 | 9.7 | 0.21 s | 0.8 s |
| 16 | 15.7 | 0.43 s | 1.4 s |
| 19+ | 19.1-19.3 (saturated) | 0.9 s | 1.8-1.9 s |

Search-only saturates at about 19 req/s (about 14 after #355). The k6 side reported 14% failures (client dial timeouts) only once the offered rate went far beyond that, up to 40 req/s; the server itself returned no non-200 responses.

The gain is about 35%, far less than the 4x local saving in scoring time, because scoring is no longer the only large cost. Span medians at saturation: `search.candidates` 217 ms, `search.count` 207 ms, `search.score` 194 ms, `search.page_metadata` 296 ms (24 table point reads; search results do not use the tile rows yet), `search.tail` 304 ms (pages past the window). The next levers are tile rows for search result pages and the count query.

### After PR #362 (search result pages from tile rows), search-only ramp, one 200k library, 5 core replicas

Same ramp as above (1 to 40 req/s), server-side per-minute figures from the core request logs:

| Offered (approx.) | Served req/s | Server p50 | Server p95 |
|---|---|---|---|
| 10 | 10.4 | 0.12 s | 0.6 s |
| 17 | 16.9 | 0.14 s | 0.7 s |
| 23 | 23.2 | 0.21 s | 1.0 s |
| 27+ | 26-27 (saturated) | 0.5-0.6 s | 1.5-1.6 s |

Search-only saturates at about 27 req/s (about 19 after the 1000 window, about 14 after #355, 8.7 originally). The server returned no non-200 search responses; the k6 side reported 4.7% failures (client timeouts) once the offered rate went beyond the ceiling.

`search.page_metadata` fell from 296 ms to 3 ms at the median (24 table reads replaced by tile rows). Span medians now: `search.candidates` 98 ms, `search.score` 101 ms, `search.count` 168 ms, `search.tail` 291 ms (pages past the ranked window). The count query and the tail are the largest remaining search costs.

### After PR #364 (index on the default gallery order, schema v10), deep offsets, one 200k library, core at its normal single replica

`/api/photos?sort=capture&offset=N&limit=24`, 12 requests per offset, timed from outside Azure (so each figure includes about 0.1-0.15 s of network):

| Offset | p50 | max |
|---|---|---|
| 0 | 172 ms | 704 ms (first request) |
| 50,000 | 150 ms | 228 ms |
| 100,000 | 163 ms | 203 ms |
| 190,000 | 160 ms | 319 ms |

Deep paging is now flat: about 6 s at offset 190k before. Locally the SQL went from 375 ms to 3 ms at 190k. Rebuilding library 0 as v10 took about 9 min.

### After PR #366 (cheaper result count), search-only ramp, one 200k library, 5 core replicas

Ramp 1 to 45 req/s (6 min plus 1 min hold), server-side per-minute figures from the core request logs:

| Offered (approx.) | Served req/s | Server p50 | Server p95 |
|---|---|---|---|
| 8 | 8.2 | 0.07 s | 0.6 s |
| 15 | 15.3 | 0.08 s | 0.4 s |
| 23 | 22.9 | 0.11 s | 0.5 s |
| 30 | 29.7 | 0.13 s | 0.7 s |
| 34+ | 34-35 (saturated) | 0.40-0.42 s | 1.2 s |

Search-only saturates at about 34 req/s (about 27 after #362, 19 after the 1000 window, 14 after #355, 8.7 originally). The server returned no non-200 search responses; k6 reported 1.0% client failures beyond the ceiling.

`search.count` fell from 168 ms to 2 ms at the median (the count now comes from the FTS index and is computed once per cached window). Span medians now: `search.candidates` 91 ms, `search.score` 93 ms, `search.tail` 206 ms (pages past the ranked window), `search.page_metadata` 3 ms. The tail is the largest remaining search cost.

### Mixed traffic and replica scaling with all the above fixes (#345-#366), one 200k library

Mixed traffic (90% gallery pages of which 20% deep offsets and 5% by name, 10% search; `GALLERY_PAGES_FROM_DB=true`), 6 min ramp plus 1 min hold, core pinned (`minReplicas = maxReplicas`) at 0.5 vCPU per replica. Server-side per-minute figures from the core request logs:

| Replicas | Offered at the top | Served at the top | p50 / p95 at the top | Failures |
|---|---|---|---|---|
| 5 | 45 req/s | 42.7 req/s | 81 ms / 520 ms | 0 of 11,162 |
| 10 | 90 req/s | 89.5 req/s | 105 ms / 588 ms | 0 of 21,962 |

Neither run reached saturation: latency was still low at the highest rate offered, so these are lower bounds. The mixed ceiling was about 14.5 req/s at 5 replicas before the tile rows, the smaller search window and the cheaper count (#354-#366). Doubling the replicas doubled the rate served at the same latency, so throughput scaled linearly to 10 replicas (the Consumption quota allowed it).

Users at one call per 10 s, assuming the same mix: at least about 450 on 5 replicas and about 900 on 10, per 200k library in use. This assumes users spread over libraries that fit the per-replica cache (about 2 per replica) or are routed to a fixed replica; it is an assumption, not a measurement of real user behaviour.

### Ceiling at 20 core replicas, mixed ramp 60 to 260 req/s over 8 min (+1 min hold), one 200k library
Same mix as the 5 and 10 replica runs (10% search, 20% of gallery requests at deep offsets). Served requests per minute (server logs) rose in step with the offered rate up to about 205 req/s (minute 6 of the ramp) and then stayed flat at 200-207 req/s while the offered rate went on to 260. So the knee is about 205 req/s on 20 replicas, about 10 req/s per 0.5 vCPU replica, in line with 42.7 at 5 and 89.5 at 10 (9 per replica): scaling stays linear out to 20 replicas. Past the knee the run shows 1.6% failed (client `dial: i/o timeout`), gallery p50 0.55 s, p95 3.8 s, 5,473 dropped iterations; the k6 container (4 vCPU) was not the limit at 150 req/s average. At 1 request per user per 10 s that is about 2,000 concurrent users on 20 replicas (an assumption about usage, not measured).

## Upload wave of 10,000 photos (2026-11-30, forenklad2, default scaling)

Setup: a new wave-enrolled empty library (wave libraries can only be created empty, so the seeded 200k libraries cannot be wave libraries). 10,000 real COCO photos (about 160 KB each, EXIF added: dates 2012-2026, GPS on about 60% of events) uploaded through the real web client (headless Chromium on a VM in the same region). Vision, cluster and core at their normal limits (vision max 1 replica, core min 1 / max 5). A steady 10 req/s of gallery and search traffic ran on the 200k library for the whole wave (45,000 requests).

| Time (UTC) | Event |
|---|---|
| 18:28:51 | upload starts (the browser opens two upload sessions: 8,000 and 1,999 photos; each becomes its own wave, and waves run one after another) |
| 18:30-18:51 | first session uploads (about 21 min) |
| 18:51-18:57 | second session uploads |
| 18:50-19:55 | vision, about 6,000 photos per hour (one worker); the long pole |
| 19:45-19:47 | clustering, about 2 min |
| about 19:56 | first wave published: 9,868 photos visible, 87 min after the start |
| 20:08 | second wave published: all 10,049 visible, 99 min after the start |

Findings:
1. Nothing from a wave is visible until its wave is published. For a 10k upload that is about 90 minutes after the start, about an hour after the last byte arrived. Vision throughput sets this, not the index.
2. Browsing was not affected: 0 failures in 44,998 requests; server-side p50 stayed at about 35 ms in every 10-minute window; client-side gallery p50 42 ms / p95 461 ms, search p50 140 ms / p95 688 ms (a few 13-17 s outliers in the first minutes).
3. Wave bookkeeping: about 53,000 rows in the jobs table for 10,049 photos (about 5 per photo: item, admitted-source, source-attempt, source-completion, and a per-photo `e` row, plus about 2,600 published-source rows). This is about 1 million rows at 200k photos. See the wave-history expiry backlog item.
4. Photos uploaded after the first session closes wait for the earlier wave to publish before they show, which is why 181 photos were missing for about 12 minutes.

Not covered: COCO photos are about 20 times smaller than phone photos, so upload time and vision cost per photo are understated; one batch size only (10k); no growth steps to 50k or beyond.

## Findings and fixes

1. Gallery rows were fetched with `RowKey eq ... or ...` filters. Table Storage runs these as a partition walk. On a 200k library, scattered rows had median 48 s, against 0.24 s as parallel point reads. Fix: point reads at 10k+ rows (PR #345, merged).
2. After #345, core was CPU-bound on search scoring (4000 candidates: 1.5 s on a laptop, 6-13 s on a replica). Memoising the pure text normalisers made it 3.5-6.7x faster with identical scores (PR #346, merged). Mixed ramp ready rate went 47% (before) to 43% (#345 only) to 86% (#345 + #346).
3. Cache churn (gallery-only rotate test): with more active libraries than fit in the per-replica cache, every replica reloads databases constantly. Loads use CPU and about 450 MB each, and gunicorn workers are killed with "SIGKILL, perhaps out of memory". Degradation starts at 4 libraries (p50 10 s) and is severe at 5 (46% failed). An earlier mixed-traffic rotate run (10% search) failed even with 3 libraries; that run was CPU-saturated by search scoring, not cache-limited, so mixed-traffic rotate results at 6 req/s are not a clean cache measurement.

4. Session affinity (PR #348): with ingress sticky sessions on and one pinned client per library (5 libraries, 5 replicas), 98.5% of responses were ready and cold loads fell to about 1 per 5 minutes once warm. With about 20 clients per library, sticky sessions did nothing (205 loads, 89% failed), because every replica still saw every library. The verifying run offered only about 2 req/s, so the throughput ceiling with affinity is not measured.

5. Staleness with tile rows on (measured 2026-11-30, 5 core replicas): a rating changed through one replica shows at once on that replica (`recent_writes` is process-local) but other replicas serve the old value until the index delta reaches them: first fresh response at about 304 s, last stale at about 306 s. Single-replica installs are not affected. Accepted as is: the flag stays off by default. A cross-replica "recently changed" marker read per page would close the gap if it is ever needed.

## Not fixed or not measured

- Gallery CPU: about 80 ms of CPU per 24-row page is the Azure SDK cost of 24 point reads (about 3.4 ms each, the same with column projection). Fewer table calls per page is the next lever.
- Deep OFFSET: about 6 s at 190k.
- Scale-out lag of about 100 s.
- Upload-wave cost on 50k/100k/200k libraries: not measured. It needs real uploads with media and vision; the seeded libraries are metadata only.
- Search-only knee: only a ramp that failed 72% was run; the exact knee is not known. Search is the main CPU cost and the next thing to optimise.
- One point-read run had a 92 s outlier that was not explained.
- Regional vCPU quota: not checked.

## Ways to raise the cache ceiling (not built)

- Route each library to the same replica (sticky routing). This is an infrastructure change.
- More memory per replica, so more databases fit.
- Lighter unpack and load.
- Move search to the phone app. The planned local-first app would remove most of this load from the server.
