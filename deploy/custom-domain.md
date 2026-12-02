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
