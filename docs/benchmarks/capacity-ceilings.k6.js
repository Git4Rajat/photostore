// Capacity-ceiling load test for seeded synthetic libraries (see backend/scripts/seed_synthetic_library.py).
// API only: gallery pages and search. No media bytes, uploads, or AI. Test environments only.
//
//   k6 run -e BASE_URL=https://<core-host> -e LIBRARIES_FILE=/abs/manifest.json -e SCENARIO=rotate \
//          -e RATE=20 -e DURATION=5m capacity-ceilings.k6.js
//
// LIBRARIES_FILE is the seeder's manifest: [{ libraryId, email, password, photoCount }, ...].
// Each library signs in once in setup() (one login per library, so the per-account throttle is not hit).
//
// SCENARIO:
//   steady  constant arrival RATE req/s spread over the first LIB_COUNT libraries (default 1): per-library warm cost
//   rotate  constant arrival RATE req/s, each request picking a RANDOM library out of LIB_COUNT: cache-churn cliff
//   pinned  like rotate, but each virtual user keeps one library (and its cookie jar): models real clients, and shows
//           whether ingress session affinity keeps each replica's search-database cache small
//   ramp    ramping arrival rate from RATE up to RATE_MAX over DURATION: finds the throughput knee
//   Arrival-rate (open-loop) executors are used on purpose: a slow server does not slow the offered load,
//   so saturation shows up as growing latency and dropped iterations instead of being hidden.
//
// SEARCH_SHARE (default 0.1) is the fraction of requests that are searches; the rest are gallery pages.
// DEEP_SHARE / NAME_SHARE shape the gallery requests (see below); set both to 0 for pure first-page traffic.
import http from 'k6/http';
import { check, sleep } from 'k6';
import { SharedArray } from 'k6/data';
import { Rate, Trend, Counter } from 'k6/metrics';

const base = (__ENV.BASE_URL || '').replace(/\/$/, '');
if (!base.startsWith('https://') || !__ENV.LIBRARIES_FILE) throw new Error('Set HTTPS BASE_URL and LIBRARIES_FILE');
const scenario = __ENV.SCENARIO || 'steady';
const rate = Number(__ENV.RATE || 5);
const rateMax = Number(__ENV.RATE_MAX || rate * 10);
const duration = __ENV.DURATION || '5m';
const searchShare = Number(__ENV.SEARCH_SHARE || 0.1);
// Of the gallery requests: share that jump to a random deep offset, and share sorted by name (default 0.2 / 0.05).
const deepShare = __ENV.DEEP_SHARE === undefined ? 0.2 : Number(__ENV.DEEP_SHARE);
const nameShare = __ENV.NAME_SHARE === undefined ? 0.05 : Number(__ENV.NAME_SHARE);

const libraries = new SharedArray('libraries', () => JSON.parse(open(__ENV.LIBRARIES_FILE)));
const libCount = Math.min(Number(__ENV.LIB_COUNT || (scenario === 'steady' ? 1 : libraries.length)), libraries.length);
if (libCount < 1) throw new Error('No libraries in manifest');

const ready = new Rate('library_ready');
const galleryMs = new Trend('gallery_ready_ms', true);
const searchMs = new Trend('search_ready_ms', true);
const searchResults = new Counter('search_nonempty');

const perLib = Number(__ENV.PER_LIB || 1);
const scenarios = {
  // One closed-loop client per library (PER_LIB clients each), total about RATE req/s when the server keeps up.
  pinned: { executor: 'constant-vus', vus: Math.min(Number(__ENV.LIB_COUNT || 1), 1000) * perLib, duration },
  steady: { executor: 'constant-arrival-rate', rate, timeUnit: '1s', duration, preAllocatedVUs: 50, maxVUs: 400 },
  rotate: { executor: 'constant-arrival-rate', rate, timeUnit: '1s', duration, preAllocatedVUs: 50, maxVUs: 400 },
  ramp: {
    executor: 'ramping-arrival-rate', startRate: rate, timeUnit: '1s', preAllocatedVUs: 100, maxVUs: 800,
    stages: [{ duration, target: rateMax }, { duration: '1m', target: rateMax }],
  },
};
if (!scenarios[scenario]) throw new Error(`Unknown SCENARIO ${scenario}`);

export const options = {
  setupTimeout: '600s', // logins plus waiting for every library's search database
  scenarios: { load: scenarios[scenario] },
  // Thresholds only mark the run; capacity is read from the trend and dropped_iterations output.
  thresholds: {
    http_req_failed: ['rate<0.01'],
    gallery_ready_ms: ['p(95)<500'],
    search_ready_ms: ['p(95)<2000'],
  },
  summaryTrendStats: ['avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

export function setup() {
  const tokens = [];
  for (let i = 0; i < libCount; i++) {
    const lib = libraries[i];
    const res = http.post(`${base}/api/auth/login`, JSON.stringify({ email: lib.email, password: lib.password }),
      { headers: { 'Content-Type': 'application/json' }, timeout: '120s' });
    if (res.status !== 200) throw new Error(`login failed for library ${i}: ${res.status}`);
    tokens.push(res.json('token'));
  }
  // Wait for every library's search database to be ready before the clock starts.
  const deadline = Date.now() + 30 * 60 * 1000;
  for (let i = 0; i < libCount; i++) {
    for (;;) {
      const status = http.get(`${base}/api/photos/index-status`, { headers: { Authorization: `Bearer ${tokens[i]}` }, timeout: '60s' });
      // index-status says ready while a new schema's database is still being built; a page is only complete
      // once it carries neither indexPartial nor indexBuilding.
      const page = http.get(`${base}/api/photos?limit=1`, { headers: { Authorization: `Bearer ${tokens[i]}` }, timeout: '60s' }); // also nudges a build
      let complete = false;
      try { const body = page.json(); complete = page.status === 200 && !body.indexPartial && !body.indexBuilding; } catch (_) { complete = false; }
      if (status.status === 200 && status.json('ready') === true && complete) break;
      if (Date.now() > deadline) throw new Error(`library ${i} not ready in time`);
      // eslint-disable-next-line no-undef
      sleepSeconds(10);
    }
  }
  return { tokens };
}

function sleepSeconds(s) { const end = Date.now() + s * 1000; while (Date.now() < end) { /* setup-only wait */ } }

const QUERIES = ['beach', 'conference', 'france', 'keynote', 'exam', 'city', 'mountain', 'travel', 'paris', 'night'];

export default function (data) {
  const index = scenario === 'steady' ? 0 : scenario === 'pinned' ? (__VU - 1) % libCount : Math.floor(Math.random() * libCount);
  const lib = libraries[index];
  const isSearch = Math.random() < searchShare;
  let route;
  if (isSearch) {
    route = `/api/photos/search?q=${QUERIES[Math.floor(Math.random() * QUERIES.length)]}&limit=24`;
  } else {
    // Mostly the first pages; some deep offsets expose LIMIT/OFFSET cost.
    const offset = Math.random() >= deepShare ? 0 : Math.floor(Math.random() * Math.max(1, lib.photoCount - 24));
    const sort = Math.random() < nameShare ? 'name' : 'capture';
    route = `/api/photos?sort=${sort}&offset=${offset}&limit=24`;
  }
  const res = http.get(base + route, {
    headers: { Authorization: `Bearer ${data.tokens[index]}` },
    tags: { name: isSearch ? 'search' : 'gallery', library: String(index) }, timeout: '60s',
  });
  let body = null;
  try { body = res.json(); } catch (_) { body = null; }
  const ok = res.status === 200 && body && Array.isArray(body.photos)
    && !body.indexBuilding && !body.indexPartial && !body.searchIndexBuilding
    && (isSearch || body.total === lib.photoCount);
  ready.add(Boolean(ok));
  check(res, { 'ready library response': () => Boolean(ok) });
  if (scenario === 'pinned') sleep((libCount * perLib) / rate); // paces each client so the total is about RATE req/s
  if (ok) {
    (isSearch ? searchMs : galleryMs).add(res.timings.duration);
    if (isSearch && body.photos.length > 0) searchResults.add(1);
  }
}
