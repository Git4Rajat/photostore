// Cloudflare Worker for the web app hostname: serve the UI shell from the edge
// cache at once, and refresh it in the background once it is older than
// FRESH_SECONDS. This is the "serve stale, refetch later" behaviour that
// Cloudflare's own cache settings do not provide on the free plan, and it keeps
// the scaled-to-zero web app asleep except for the background refresh.
//
// Only the UI shell is handled (index.html, env.js, core-warmup.js and SPA
// routes). Everything else (hashed assets, /health) passes straight through.
// See README.md for setup. Any failure falls back to a plain pass-through.

const FRESH_SECONDS = 60;           // older than this: still served, then refreshed
const STORE_SECONDS = 31536000;     // how long the edge may keep a stored copy
const CACHED_AT = 'x-edge-cached-at';

// Path of the stored copy for a request, or null when the request is not shell.
export function shellKey(pathname) {
  if (pathname === '/env.js' || pathname === '/core-warmup.js' || pathname === '/index.html') return pathname;
  if (pathname === '/') return '/index.html';
  const last = pathname.split('/').pop();
  if (pathname !== '/health' && !last.includes('.')) return '/index.html'; // SPA route
  return null;
}

async function fetchOrigin(url, env) {
  const headers = env.ORIGIN_AUTH_SECRET ? { 'X-Origin-Auth': env.ORIGIN_AUTH_SECRET } : {};
  return fetch(url, { headers });
}

async function refresh(cache, cacheKey, url, env) {
  const res = await fetchOrigin(url, env);
  if (!res.ok) return;
  const stored = new Response(await res.arrayBuffer(), res);
  stored.headers.set('Cache-Control', `public, max-age=${STORE_SECONDS}`);
  stored.headers.set(CACHED_AT, String(Date.now()));
  await cache.put(cacheKey, stored);
}

function toVisitor(res, state) {
  const out = new Response(res.body, res);
  out.headers.delete(CACHED_AT);
  out.headers.set('Cache-Control', 'no-cache');   // browsers always ask the edge
  out.headers.set('X-Edge-Cache', state);
  return out;
}

async function handle(request, env, ctx, cache) {
  if (request.method !== 'GET') return fetch(request);
  const url = new URL(request.url);
  const key = shellKey(url.pathname);
  if (!key) return fetch(request);

  const originUrl = url.origin + key;
  const cacheKey = new Request(originUrl);
  const hit = await cache.match(cacheKey);
  if (hit) {
    const ageSeconds = (Date.now() - Number(hit.headers.get(CACHED_AT) || 0)) / 1000;
    const stale = !(ageSeconds < FRESH_SECONDS);
    if (stale) ctx.waitUntil(refresh(cache, cacheKey, originUrl, env).catch(() => {}));
    return toVisitor(hit, stale ? 'STALE' : 'HIT');
  }

  // Nothing stored yet (first visit, purge, eviction): this visitor waits.
  const res = await fetchOrigin(originUrl, env);
  if (res.ok) ctx.waitUntil(refresh(cache, cacheKey, originUrl, env).catch(() => {}));
  return toVisitor(res, 'MISS');
}

export default {
  async fetch(request, env, ctx) {
    try {
      return await handle(request, env, ctx, caches.default);
    } catch (err) {
      return fetch(request);   // fail open
    }
  },
};

export { handle };
