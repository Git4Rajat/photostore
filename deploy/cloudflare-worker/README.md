# UI edge cache Worker (optional)

Serves the web app's UI shell (`index.html`, `env.js`, `core-warmup.js` and SPA
routes) from Cloudflare's edge cache instantly, and refreshes it in the
background once it is older than 60 s. A visitor after any quiet period gets the
page at once while the scaled-to-zero web app wakes only for the refresh.
Cloudflare's own cache settings cannot do this on the free plan (measured: after
`s-maxage` it revalidates synchronously and waits for the app).

Only the web hostname is covered. Uploads never touch it (photos go straight to
storage, and the upload API lives on other hostnames).

The first visit after a purge or an eviction still waits for the app, and after a
deploy the first visitor can get the previous page once, so **purge Cloudflare's
cache after each deploy** (Caching, Purge Everything).

## Set up (Cloudflare dashboard)

1. **Workers & Pages, Create, Worker.** Name it `ui-edge-cache`, deploy the
   starter, then **Edit code**, paste `worker.js`, and **Deploy**.
2. **Settings, Variables and Secrets:** add a **Secret** `ORIGIN_AUTH_SECRET` with
   the same value as the origin secret (if origin lockdown is on). The Worker's own
   requests to the app need it. Skip if the secret check is off.
3. **Settings, Domains & Routes, Add, Route:** `app.<domain>/*` on your zone.
   Set the **failure mode to "Fail open (proceed)"** so requests still reach the
   app if the Worker cannot run.
4. **Caching, Cache Rules:** change the `app.` rule to **Bypass cache**, so the
   Worker's requests reach the app. Hashed JS/CSS are still cached by default.
   Leave the API hosts on **Bypass cache**.
5. **Purge Everything.**

## Check

```bash
curl -sI https://app.<domain>/ | grep -i -E 'x-edge-cache|cf-cache-status'
```

`X-Edge-Cache` is `MISS` on the first request, then `HIT` (within 60 s) or
`STALE` (served at once and refreshed in the background).

## Test

```bash
node --test deploy/cloudflare-worker/worker.test.mjs
```
