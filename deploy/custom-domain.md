# Custom domain (optional, e.g. behind Cloudflare)

By default the apps are served at Azure's `*.azurecontainerapps.io` addresses.
Setting **Custom domain** on the deploy form (the `customDomain` parameter)
serves them on a domain you own instead. Leave it empty to change nothing.

Works on the default Consumption plan; the certificates are free Azure managed
certificates. A certificate can only be created once its hostname is on the app, so
it takes two deployments (the `customDomainBind` parameter / form checkbox).

## Hostnames

| Hostname | App |
|---|---|
| `app.<domain>` | web |
| `api.<domain>` | core |
| `upload.<domain>` | upload |
| `indexer.<domain>` | indexer |
| `recovery.<domain>` | recovery |
| `archive.<domain>` | archive |

The app's base URLs, CORS origin and CSP follow the new names.

## What you need

- A domain you own, with DNS managed at Cloudflare (free plan is enough).
- Two DNS records per hostname, created **before** the deployment:
  - `CNAME  <host>  ->  <that app's Azure address>`
  - `TXT    asuid.<host>  ->  <customDomainVerificationId>`
  - Azure addresses and the verification ID are in the deployment outputs and
    the Container Apps environment in the portal. Keep the records **DNS-only
    (grey cloud)** until the deployment finishes.

## Steps

Create the DNS records first (the Azure addresses and verification ID exist only
once the app is deployed, so a fresh install deploys once without a domain
first and then continues as an upgrade).

1. Deploy with the domain set and `customDomainBind` **false**: adds the hostnames
   unbound and creates the free managed certificates.
2. Deploy again with `customDomainBind` **true** (tick the form's checkbox):
   binds the certificates.

Then, in Cloudflare:

1. Switch the records to proxied (orange cloud).
2. SSL/TLS mode: **Full (strict)**.
3. Add a rule to bypass the cache for `api.`, `upload.`, `indexer.`, `recovery.`
   and `archive.`.

A deployment restarts the apps and aborts in-flight browser uploads, so run it
when no upload is running.

## Rolling out a backend change (for example the client-IP fix)

Template changes and image changes ship separately. The custom-domain template
is enough to serve the domain; the client-IP handling only takes effect once the
backend image that contains it is running.

1. **Publish images:** run the *Publish public container images* workflow on
   `main` (Actions, then Run workflow). It needs admin approval in the `publish`
   environment, builds the backend, frontend and vision images, and a follow-up
   job pins the new digests into the template defaults on `main`.
2. **Wait for the pin commit** ("Pin Deploy to Azure image defaults to release
   digests") before deploying, so the template and images match.
3. **Redeploy as an upgrade** from the updated template with the same
   custom-domain settings (`customDomain` set, `customDomainBind` true). Run it
   when no upload is running: it restarts the apps and aborts in-flight browser
   uploads.
4. **Verify:** sign in from two networks and confirm failed logins from one do not
   throttle the other; the service logs show the visitor address, not a
   Cloudflare one.

## Client IP behind Cloudflare

When the connecting peer is a Cloudflare address the backend takes the visitor
from `CF-Connecting-IP` (`backend/cloudflare_proxy.py`), so login throttling and
rate limits see the real client. The address list is from
<https://www.cloudflare.com/ips/>; refresh it there if Cloudflare changes it.

## Caching the UI at Cloudflare (hides the web app's wake-up)

The web app scales to zero, so after idle the first visitor waits for it to
start (about 25 s). Its `index.html`, `env.js` and `core-warmup.js` are the same
for everyone, so Cloudflare can serve them without asking the app. Measured: with
the app asleep, honouring the app's own `s-maxage=60, stale-while-revalidate`
headers does **not** help, because Cloudflare revalidates synchronously after 60 s
and waits for the app (status `REVALIDATED`, 24.5 s). The edge has to treat the
copy as fresh for longer instead.

**Recommended: the edge-cache Worker** ([`deploy/cloudflare-worker/`](cloudflare-worker/README.md)).
It serves the cached page at once and refreshes it in the background, so a visit
after any quiet period never waits for the app. With it, **delete the `app.` Cache
Rule** (do not bypass the hostname: that also stops Cloudflare caching the JS/CSS
assets and every asset request then wakes the app).

**Simpler alternative without a Worker:** add a **Cache Rule** for the `app.` hostname:
- **Cache eligibility:** Eligible for cache.
- **Edge TTL:** *Ignore cache-control header and use this TTL*, **7 days**.
- **Browser TTL:** *Respect origin TTL* (the app sends `max-age=0`, so browsers
  recheck every load; without this Cloudflare tells browsers to keep the page for
  hours and a new release is not picked up).

Leave the API hosts on **Bypass cache**.

**Purge Cloudflare's cache after each deploy** (Caching, Purge Everything). This
is essential: a cached `index.html` can name old JS files that the new image no
longer has, and with a 7-day edge TTL it keeps being served until purged or
expired, which breaks the page. Verify with
`curl -sI https://app.<domain>/ | grep -i cf-cache-status` (second request
should be `HIT`).

Limits: a visit within the TTL is served from the edge and the web app stays
asleep, but once a week, after a purge, or after Cloudflare evicts a rarely
requested file, one visitor still waits for the app. The API keeps its own cold
start (about 15 s), and `core-warmup.js` starts waking it as soon as the page
loads. Only Cache Reserve (paid) or serving the UI as a static site removes the
eviction case.

## Sending email from your own domain (optional)

By default password-recovery and invitation email comes from an Azure-managed
address. Set **Email sender domain** (`emailCustomDomain`, e.g. `example.com` or
`mail.example.com`) to send from `DoNotReply@<that domain>` instead. Customer-managed
domains must be verified before they can be used, so it takes two deployments:

1. Deploy with `emailCustomDomain` set and `emailCustomDomainLink` **false**. The
   `emailDnsRecords` output lists the records to add: a domain-verification TXT,
   an SPF TXT, and two DKIM CNAMEs (`selector1-azurecomm-prod-net._domainkey`,
   `selector2-azurecomm-prod-net._domainkey`).
2. Add them at your DNS host, **DNS-only**. A name may hold only one SPF record:
   if the domain already has one (for example a "send no mail" `v=spf1 -all`),
   replace it with the value Azure gives. Do not add a second.
3. Ask Azure to check each record (once per type: `Domain`, `SPF`, `DKIM`, `DKIM2`)
   and wait until the domain shows verified:

   ```bash
   az rest --method post --url "https://management.azure.com/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Communication/emailServices/<emailServiceName>/domains/<domain>/initiateVerification?api-version=2023-04-01" --body '{"verificationType":"Domain"}'
   ```

   Repeat with `SPF`, `DKIM` and `DKIM2`; read the result with a GET on the same
   domain resource (`properties.verificationStates`).
4. Deploy again with `emailCustomDomainLink` **true**: the domain is linked and the
   apps send from it. The managed domain stays linked as a fallback.

Keep a DMARC record for the domain (for example `p=quarantine` while testing,
then `p=reject`). A DKIM-signed message from this domain passes it.

**Do not publish a null MX (`0 .`) on the sender domain.** Some "this domain sends no
mail" presets add one. iCloud/Apple mail servers then reject every message with
`550 5.7.27 Sender address rejected: Domain does not accept mail (nullMX)` (ACS reports
`SenderAddressHasNullMx`), while Gmail still accepts it, so only some recipients
(typically invites to iCloud/me.com/Hide-My-Email addresses) silently never arrive.
Remove the null MX, or point the domain at a real mailbox host (for example Cloudflare
Email Routing). Delivery results, including bounces like this, are in the
`ACSEmailStatusUpdateOperational` table of the Log Analytics workspace.

## Origin lockdown (optional)

Without it, anyone who learns an app's `*.azurecontainerapps.io` address can skip
Cloudflare. Two layers close that, both optional and off by default:

1. **`restrictToCloudflare`** (form checkbox): each app's ingress allows only
   Cloudflare's IPv4 ranges. Turn it on after the domain works behind the proxy.
   Internal HTTP fallback calls between apps use the public address and are
   blocked; the queue path (the normal one) is unaffected.
2. **`originAuthSecret`** (form password box): the apps and the web container
   refuse any request without header `X-Origin-Auth: <secret>`; `/health` stays
   open. Other Cloudflare customers share Cloudflare's address ranges, so the
   secret is what stops them. Use letters, digits, `-` and `_`.

   In Cloudflare, add a **Transform Rule, Modify Request Header**: for hostnames
   `app.`, `api.`, `upload.`, `indexer.`, `recovery.` and `archive.`, **Set static**
   header `X-Origin-Auth` to the same secret. Create the rule **before** deploying
   with the secret, or the site returns 403 until you do.

Order: add the rule, deploy with the secret, check the site, then enable
`restrictToCloudflare`. The secret is also sent on the apps' own internal
requests. To rotate it, update the rule and redeploy with the new value; expect
a short window of 403s.

## Not covered

- **Certificate renewal behind the proxy** is unverified: Azure's renewal check
  can need to see the DNS records. If it fails, switch the affected host to
  DNS-only or use a Cloudflare Origin certificate.
- The share-snapshot origin and the email sender domain are unchanged.
