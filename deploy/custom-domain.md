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

## Not covered

- **Certificate renewal behind the proxy** is unverified: Azure's renewal check
  can need to see the DNS records. If it fails, switch the affected host to
  DNS-only or use a Cloudflare Origin certificate.
- **Origin lockdown** (refusing traffic that skips Cloudflare) is separate work:
  some app-to-app calls use the public addresses today and would be blocked by
  an IP allowlist.
- The share-snapshot origin and the email sender domain are unchanged.
