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
| 3 | Active 200k libraries per core replica | about 3 (1200 MB budget / 383 MB). With 5 libraries at 6 req/s: 89% timeouts, 10% ready, gallery p50 18 s | rotate, 8 min | High for the cliff, low for the exact count (3 vs 4 not tested) |
| 4 | Cold load of one 200k database | download p50 2.5 s (max 36 s), unpack p50 4.9 s (p95 10 s); each load peaks at about 430-457 MB RSS | rotate logs, 192 loads | High |
| 5 | Scale-out lag | about 100 s to reach 5 replicas | ramp | Medium |
| 6 | Build time of a 200k database on the single index-worker | 781 s; seeding about 500 rows/s, build about 360 rows/s | seeding and build logs | Medium |

## Findings and fixes

1. Gallery rows were fetched with `RowKey eq ... or ...` filters. Table Storage runs these as a partition walk. On a 200k library, scattered rows had median 48 s, against 0.24 s as parallel point reads. Fix: point reads at 10k+ rows (PR #345, merged).
2. After #345, core was CPU-bound on search scoring (4000 candidates: 1.5 s on a laptop, 6-13 s on a replica). Memoising the pure text normalisers made it 3.5-6.7x faster with identical scores (PR #346, merged). Mixed ramp ready rate went 47% (before) to 43% (#345 only) to 86% (#345 + #346).
3. Cache churn (rotate test): with more active libraries than fit in the per-replica cache, every replica reloads databases constantly. Loads use CPU and about 450 MB each, gunicorn workers are killed with "SIGKILL, perhaps out of memory", and requests time out. This is a cliff, not a slope.

4. Session affinity (PR #348): with ingress sticky sessions on and one pinned client per library (5 libraries, 5 replicas), 98.5% of responses were ready and cold loads fell to about 1 per 5 minutes once warm. With about 20 clients per library, sticky sessions did nothing (205 loads, 89% failed), because every replica still saw every library. The verifying run offered only about 2 req/s, so the throughput ceiling with affinity is not measured.

## Not fixed or not measured

- Gallery CPU: about 80 ms of CPU per 24-row page is the Azure SDK cost of 24 point reads (about 3.4 ms each, the same with column projection). Fewer table calls per page is the next lever.
- Deep OFFSET: about 6 s at 190k.
- Scale-out lag of about 100 s.
- Upload-wave cost on 50k/100k/200k libraries: not measured. It needs real uploads with media and vision; the seeded libraries are metadata only.
- Search-only ramp: not run.
- One point-read run had a 92 s outlier that was not explained.
- Regional vCPU quota: not checked.

## Ways to raise the cache ceiling (not built)

- Route each library to the same replica (sticky routing). This is an infrastructure change.
- More memory per replica, so more databases fit.
- Lighter unpack and load.
- Move search to the phone app. The planned local-first app would remove most of this load from the server.
