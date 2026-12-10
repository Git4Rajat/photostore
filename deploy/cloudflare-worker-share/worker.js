// Cloudflare Worker that puts our own domain in front of the storage account's static website,
// which serves shared-album snapshot pages (backend/share_snapshot.py).
//
// The static website only answers for its own *.web.core.windows.net host, and Cloudflare's free
// plan cannot rewrite the Host header with an Origin Rule. A Worker can: fetch() to the storage
// host sends that host. The Worker also keeps the response as the storage account sent it, so
// cache headers decide caching: album pages and manifests are no-cache (revocation and edits take
// effect at once), thumbnails and previews cache for an hour, the versioned app bundle (app/<v>/)
// is immutable and cached at the edge for a year.
//
// Configure the plain variable ORIGIN_HOST (e.g. acct.z6.web.core.windows.net). See README.md.

const IMMUTABLE_PREFIX = '/app/';

export function originUrl(requestUrl, originHost) {
  const url = new URL(requestUrl);
  return `https://${originHost}${url.pathname}${url.search}`;
}

export async function handle(request, env) {
  if (!env.ORIGIN_HOST) return new Response('Share domain is not configured', { status: 500 });
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return new Response('Method not allowed', { status: 405, headers: { Allow: 'GET, HEAD' } });
  }
  const url = new URL(request.url);
  // Build a fresh request so no client (or Cloudflare geo) headers reach Azure; Azure rejects
  // some of them (non-ASCII cf-ip* values).
  const headers = {};
  for (const name of ['if-none-match', 'if-modified-since', 'range']) {
    const value = request.headers.get(name);
    if (value) headers[name] = value;
  }
  const init = { method: request.method, headers };
  if (url.pathname.startsWith(IMMUTABLE_PREFIX)) init.cf = { cacheEverything: true };
  return fetch(originUrl(request.url, env.ORIGIN_HOST), init);
}

export default {
  async fetch(request, env) {
    return handle(request, env);
  },
};
