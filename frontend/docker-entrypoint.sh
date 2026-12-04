#!/bin/sh
set -eu

API_BASE_URL="${APP_CONFIG_API_BASE_URL:-}"
UPLOAD_BASE_URL="${APP_CONFIG_UPLOAD_BASE_URL:-$API_BASE_URL}"
# Falls back to the main API origin so environments without a dedicated
# indexer container app (not every deploy has one) keep working unchanged --
# see deploy/resources.bicep's `indexer` containerApp resource.
INDEXER_API_BASE_URL="${APP_CONFIG_INDEXER_API_BASE_URL:-$API_BASE_URL}"
# Same fallback pattern as INDEXER_API_BASE_URL -- see deploy/resources.bicep's
# `recovery` containerApp resource.
RECOVERY_API_BASE_URL="${APP_CONFIG_RECOVERY_API_BASE_URL:-$API_BASE_URL}"
# Same fallback pattern as INDEXER_API_BASE_URL -- see deploy/resources.bicep's
# `archive` containerApp resource (whole-library operations and public share links).
ARCHIVE_API_BASE_URL="${APP_CONFIG_ARCHIVE_API_BASE_URL:-$API_BASE_URL}"
SPA_BASE_URL="${APP_CONFIG_SPA_BASE_URL:-}"
AZURE_AD_TENANT_ID="${APP_CONFIG_AZURE_AD_TENANT_ID:-}"
AZURE_AD_CLIENT_ID="${APP_CONFIG_AZURE_AD_CLIENT_ID:-}"
AZURE_AD_API_SCOPE="${APP_CONFIG_AZURE_AD_API_SCOPE:-}"
AUTH_MODE="${APP_CONFIG_AUTH_MODE:-entra}"
WAVE_EXECUTION=false
if [ "${APP_CONFIG_UPLOAD_WAVE_EXECUTION_ENABLED:-false}" = "true" ]; then
  WAVE_EXECUTION=true
fi
UPLOAD_PREPARATION_PARALLEL=true
if [ "${APP_CONFIG_UPLOAD_PREPARATION_PARALLEL:-true}" = "false" ]; then
  UPLOAD_PREPARATION_PARALLEL=false
fi
UPLOAD_PREPARATION=false
if [ "${APP_CONFIG_BROWSER_UPLOAD_PREPARATION:-false}" = "true" ]; then
  UPLOAD_PREPARATION=true
fi

# Allow an explicit build timestamp override via APP_CONFIG_BUILD_TIMESTAMP.
# If not provided, try to preserve the build-time value embedded in the image's
# prebuilt env.js (written at image build time) so we can show when the app was built.
BUILD_TS="${APP_CONFIG_BUILD_TIMESTAMP:-}"

if [ -z "$BUILD_TS" ]; then
  if [ -f /usr/share/nginx/html/env.js ]; then
    BUILD_TS=$(grep -oE 'buildTimestamp: *"[^"]*"' /usr/share/nginx/html/env.js | head -n1 | sed -E 's/.*"([^"]*)"/\1/') || true
  fi
fi

cat > /usr/share/nginx/html/env.js <<EOF
window.__APP_CONFIG__ = {
	  apiBaseUrl: "${API_BASE_URL}",
	  uploadBaseUrl: "${UPLOAD_BASE_URL}",
	  indexerApiBaseUrl: "${INDEXER_API_BASE_URL}",
	  recoveryApiBaseUrl: "${RECOVERY_API_BASE_URL}",
	  archiveApiBaseUrl: "${ARCHIVE_API_BASE_URL}",
	  spaBaseUrl: "${SPA_BASE_URL}",
  azureAdTenantId: "${AZURE_AD_TENANT_ID}",
  azureAdClientId: "${AZURE_AD_CLIENT_ID}",
  azureAdApiScope: "${AZURE_AD_API_SCOPE}",
  authMode: "${AUTH_MODE}",
  buildTimestamp: "${BUILD_TS}",
  uploadWaveExecutionEnabled: ${WAVE_EXECUTION},
  browserUploadPreparation: ${UPLOAD_PREPARATION},
  uploadPreparationParallel: ${UPLOAD_PREPARATION_PARALLEL}
};
EOF

# connect-src needs the real per-deployment backend origin -- API_BASE_URL
# varies by environment (prod vs. test sandbox both use random Container Apps
# FQDNs), so this is regenerated here rather than baked in at image build
# time, same reasoning as env.js above.
#
# The page is sealed from the internet: no model, script, font or other asset
# is fetched from a third-party origin, and no image data is sent to one. Only
# this deployment's own backends and its own Azure storage are allowed. Never
# add a CDN or model hub here; ship the asset in the image instead.
# Scope Azure Blob Storage to this deployment's account when it is known
# (STORAGE_ACCOUNT_NAME); the wildcard lets script exfiltrate to any account.
if [ -n "${STORAGE_ACCOUNT_NAME:-}" ]; then
  BLOB_HOST="https://${STORAGE_ACCOUNT_NAME}.blob.core.windows.net"
else
  BLOB_HOST="https://*.blob.core.windows.net"
fi
CONNECT_SRC="wss://*.webpubsub.azure.com 'self' ${BLOB_HOST:-https://*.blob.core.windows.net} data: blob:"
if [ -n "$API_BASE_URL" ]; then
  CONNECT_SRC="${CONNECT_SRC} ${API_BASE_URL}"
fi
# INDEXER_API_BASE_URL/UPLOAD_BASE_URL both fall back to API_BASE_URL above
# when no dedicated container app is deployed for that path, so this is a
# no-op duplicate origin in that case rather than a second one to add --
# only append when actually different. UPLOAD_BASE_URL was a real,
# pre-existing gap here (not just a new one from the indexer split): it's been
# a separately-configurable origin since uploadClient was introduced, just
# never actually different from API_BASE_URL in any deployment until the
# upload service split, so this bug was latent rather than never possible.
if [ -n "$INDEXER_API_BASE_URL" ] && [ "$INDEXER_API_BASE_URL" != "$API_BASE_URL" ]; then
  CONNECT_SRC="${CONNECT_SRC} ${INDEXER_API_BASE_URL}"
fi
if [ -n "$UPLOAD_BASE_URL" ] && [ "$UPLOAD_BASE_URL" != "$API_BASE_URL" ]; then
  CONNECT_SRC="${CONNECT_SRC} ${UPLOAD_BASE_URL}"
fi
if [ -n "$RECOVERY_API_BASE_URL" ] && [ "$RECOVERY_API_BASE_URL" != "$API_BASE_URL" ]; then
  CONNECT_SRC="${CONNECT_SRC} ${RECOVERY_API_BASE_URL}"
fi
if [ -n "$ARCHIVE_API_BASE_URL" ] && [ "$ARCHIVE_API_BASE_URL" != "$API_BASE_URL" ]; then
  CONNECT_SRC="${CONNECT_SRC} ${ARCHIVE_API_BASE_URL}"
fi

# img-src needs the same backend origins as connect-src: PublicAlbumPage's
# unauthenticated <img> tags (useProtectedMedia=false, so no fetch+blob
# indirection) point straight at proxy routes like
# /public/photos/<token>/preview|thumbnail|image/<filename> on the 'archive'
# role, not just Azure Blob Storage SAS URLs -- confirmed via a live browser
# console capture showing "img-src" CSP violations on every archive-hosted
# preview once the universal-preview-tier feature made previewUrl point at
# archive instead of always resolving to a SAS URL. Built the same
# only-if-different way as CONNECT_SRC above.
IMG_SRC="'self' data: blob: ${BLOB_HOST}"
if [ -n "$API_BASE_URL" ]; then
  IMG_SRC="${IMG_SRC} ${API_BASE_URL}"
fi
if [ -n "$ARCHIVE_API_BASE_URL" ] && [ "$ARCHIVE_API_BASE_URL" != "$API_BASE_URL" ]; then
  IMG_SRC="${IMG_SRC} ${ARCHIVE_API_BASE_URL}"
fi

cat > /etc/nginx/csp.conf <<EOF
add_header Content-Security-Policy "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src ${IMG_SRC}; media-src 'self' blob: ${BLOB_HOST}; connect-src ${CONNECT_SRC}; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'" always;
EOF

# Refuse requests that did not come through Cloudflare, when a shared secret is
# set: a Transform Rule adds it as X-Origin-Auth. /health stays open for probes.
ORIGIN_AUTH_SECRET="${ORIGIN_AUTH_SECRET:-}"
case "$ORIGIN_AUTH_SECRET" in
  *[!A-Za-z0-9_-]*)
    echo "ORIGIN_AUTH_SECRET may contain only letters, digits, - and _" >&2
    exit 1
    ;;
esac
if [ -n "$ORIGIN_AUTH_SECRET" ]; then
  cat > /etc/nginx/origin-auth.conf <<EOF
set \$origin_denied 0;
if (\$http_x_origin_auth != "${ORIGIN_AUTH_SECRET}") { set \$origin_denied 1; }
if (\$uri = /health) { set \$origin_denied 0; }
if (\$origin_denied) { return 403; }
EOF
else
  : > /etc/nginx/origin-auth.conf
fi
