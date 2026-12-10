# Share-link domain Worker (optional)

Lets shared-album links use our own address (for example `https://s.photostore.cloud/s/<token>/`)
instead of the storage account's `*.web.core.windows.net` address. Free: it uses the Cloudflare
Free plan only (Workers Free allows 100,000 requests per day; the paid Workers plan is a flat
$5/month if that is ever exceeded). Nothing on Azure changes except one app setting.

Why a Worker: the storage static website only answers for its own host name, and Cloudflare's free
plan cannot rewrite the Host header with an Origin Rule (Enterprise only). A Worker's `fetch()` to the
storage host sends that host automatically.

Links already shared on the storage address keep working. The app allows both origins for the
page's API calls.

## Set up (Cloudflare dashboard)

1. Find the storage static-website host: `az storage account show -g <rg> -n <account> --query primaryEndpoints.web -o tsv`
   (use only the host part, without `https://` or the trailing `/`).
2. **Workers & Pages, Create, Worker.** Name it `share-domain`, deploy the starter, **Edit code**,
   paste `worker.js`, **Deploy**.
3. **Settings, Variables and Secrets:** add a plain **Text** variable `ORIGIN_HOST` with that host.
   No secret is needed: the static website is public by design and has no origin lockdown.
4. **Settings, Domains & Routes, Add, Custom domain:** `s.<domain>`. This creates the DNS record and
   the certificate for you. (If you use a Route instead, first add a proxied placeholder DNS record
   for `s`, for example an `AAAA` record to `100::`.)
5. **Caching, Cache Rules:** none needed. Album pages are `no-cache` and stay uncached on purpose, so
   a revoked or edited album changes at once.
6. Check: `curl -sI https://s.<domain>/s/<token>/` returns `200` with the page.
7. Redeploy the template with `shareSnapshotPublicUrl=https://s.<domain>` **added to the usual
   parameters** (custom domain, email, lockdown). **This is an infra deploy.**
8. Existing snapshot pages carry the old address in their link previews (og:image) until they are
   rebuilt (the next snapshot rebuild for that album).

## Rollback

Redeploy with `shareSnapshotPublicUrl` empty. Links go back to the storage address; links on the
custom domain keep working while the Worker stays.

## Test

```bash
node --test deploy/cloudflare-worker-share/worker.test.mjs
```
