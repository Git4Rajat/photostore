// Photostore — resource module (resource-group scoped).
//
// Provisions everything needed to run Photostore, pulling PUBLIC prebuilt
// container images from GitHub Container Registry (ghcr.io). No build step, no
// private registry, no CLI required. This module is invoked by main.bicep,
// which creates the resource group at subscription scope and deploys this into
// it — so the "Deploy to Azure" button never asks the user to pick a group.
//
// Deploys (into the resource group created by main.bicep):
//   - a Storage account with blob containers (images/thumbnails/covers);
//     metadata tables are created automatically by the app on first use
//   - dedicated Azure Files storage for worker FAISS checkpoints
//   - a Container Apps environment (+ Log Analytics workspace)
//   - container apps for each role (one image for the Python roles, selected by
//     APP_ROLE): core, upload, indexer, index-worker (or a sidecar in indexer),
//     recovery, archive, cluster and vision, plus the web SPA
//   - role assignments so the apps reach storage via managed identity
//
// Sign-in uses a single owner email + password that you set right here in the
// deploy form. Password recovery is emailed via Azure Communication Services
// (provisioned below, no DNS setup required).

@description('Base name used as a prefix for resources. Lowercase letters and numbers work best.')
@minLength(3)
@maxLength(17)
param appName string = 'photostore'

@description('Communication Services resource name. Override if the default name is already globally reserved.')
param communicationServiceName string = '${appName}-comm-${take(uniqueString(resourceGroup().id), 6)}'

@description('Azure region for all resources. Defaults to the resource group location.')
param location string = resourceGroup().location

@description('Upgrade an existing deployment in place: no owner login is seeded (the values it would use come from the existing deployment, see existing.bicep).')
param upgradeExisting bool = false
@description('Your login email. Used to sign in and to receive password-reset emails.')
param adminEmail string = ''

@description('Your login password (at least 8 characters). You can change it later inside the app.')
@secure()
param adminPassword string = ''

@description('Where Azure Communication Services stores email data. Pick the option closest to you.')
@allowed([
  'United States'
  'Europe'
  'Australia'
  'United Kingdom'
])
param emailDataLocation string = 'Europe'

@description('Prepare thumbnails, previews and metadata in the browser, and reuse accepted assets for backend processing.')
param browserUploadPreparation bool = true

@description('Public core API image. Defaults to an immutable @sha256 digest (rewritten by the publish workflow after each qualified release), never :latest, so installs never auto-upgrade. To upgrade an EXISTING deployment, override with the new release digest.')
param coreImage string = 'ghcr.io/git4rajat/photostore-backend@sha256:3333c8194763424cec8a6887ef17e585096efd7f9ce15b6f814d69ef40c953b0'

@description('Optional separate image for the core role alone (photostore-core: no ffmpeg, ExifTool, faiss or scikit-learn, so it pulls and boots faster). Empty means core shares coreImage like every other backend role. Pinned to an immutable @sha256 digest by the publish workflow.')
param coreRoleImage string = 'ghcr.io/git4rajat/photostore-core@sha256:b0c7fed0652392dcd0b6b59678f8f8320932e6bfc68c164085709e07e0b5ca61'

@description('Public web (frontend) image. Defaults to an immutable @sha256 digest, never :latest, same as coreImage above.')
param webImage string = 'ghcr.io/git4rajat/photostore-frontend@sha256:c639e6f406984bb81647fb46157f4a8e7e8a84800e3bff8c1436e33489966983'

@description('Public vision (server-side image processing) image. Separate from coreImage (unlike the clustering `cluster` role, which reuses it) because vision needs torch/open_clip/onnxruntime/opencv/mediapipe/tesseract -- multiple GB of extra weight that would slow every core/cluster cold start if bundled into their shared image. Same digest-pinning guidance as coreImage applies.')
param visionImage string = 'ghcr.io/git4rajat/photostore-ipworker@sha256:3dd50c59da2f5293746f91fc02b61431a451b7da5bfb2be85c6202e793346415'

@description('Quota in GiB for the dedicated clustering FAISS checkpoint SMB share. Local SQLite/work files remain on ephemeral storage.')
@minValue(1)
@maxValue(5120)
param clusterFileShareQuotaGiB int = 100

@description('Clustering replica floor. Must remain zero; queued and in-flight work keep the worker active. Checkpoints support recovery after idle scale-down.')
@minValue(0)
@maxValue(0)
param clusterMinReplicas int = 0

@description('Required: use a dedicated index-maintenance consumer; cluster only forwards legacy index messages.')
@allowed([true])
param dedicatedIndexWorker bool = true

@description('Scale the index maintenance worker independently from the Tools API; false retains the legacy sidecar topology.')
param separateIndexWorker bool = true

@description('Upload app: concurrent HTTP requests per replica before another replica starts. Live QA value after the 2026-11-22 portal change.')
@minValue(1)
@maxValue(256)
param uploadConcurrentRequests int = 32

@description('Read the live-index faces for a wave slice with one batched query instead of one point read per face (WAVE_CLUSTER_LIVE_FACE_PREFETCH_ENABLED). Default true: matches the code default, so a template deploy changes nothing.')
param waveClusterLiveFacePrefetchEnabled bool = true

@description('Prefetch embeddings for a wave slice in parallel instead of one read per face (WAVE_CLUSTER_EMBEDDING_PREFETCH_ENABLED). Default true: matches the code default, so a template deploy changes nothing.')
param waveClusterEmbeddingPrefetchEnabled bool = true

@description('Record and compare the carry-forward baseline in shadow mode (telemetry only, no behaviour change) (WAVE_CLUSTER_BASELINE_SHADOW_ENABLED). Default true in the template (the code default stays false).')
param waveClusterBaselineShadowEnabled bool = true

@description('Reuse the previous wave end state as the next wave clustering baseline instead of rescanning the library (WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED). Needs LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT to hit during uploads. Default true in the template (the code default stays false).')
param waveClusterBaselineCarryForwardEnabled bool = true
@description('Acknowledge merge, undo, delete, rate and set-date edits from memory and apply them in the background (WRITE_BEHIND_ENABLED; the code default stays off). Covers merge, undo, delete, rate, set-date, like and label. An edit accepted but not yet applied is lost if the replica is killed, and a failure after the acknowledgement is only logged. On by default in the template.')
param writeBehindEnabled bool = true
@description('Most photos one merged write-behind apply may hold (WRITE_BEHIND_COALESCE_MAX_NAMES). Quick edits of the same kind that wait behind a running one are applied together. 0 turns merging off. Keep it under 500, where a request goes to the job queue instead.')
@minValue(0)
param writeBehindCoalesceMaxNames int = 400
@description('Seconds a library cleanup or purge-fence claim lasts without renewal (LIBRARY_CLAIM_LEASE_SECONDS). A running holder renews it. If a replica dies mid-cleanup, the next purge waits at most this long (it used to be a fixed 600).')
@minValue(60)
param libraryClaimLeaseSeconds int = 180
@description('Minutes a QUEUED job may wait before it is shown as failed (QUEUED_JOB_STALE_MINUTES). A running job still fails after 15 minutes without progress.')
@minValue(15)
param queuedJobStaleMinutes int = 180
@description('Send short queued jobs (restore, delete, rate, set-date, album add, within the 120 s job budget) to the core lane, a consumer thread inside core, instead of the cluster app (CORE_LANE_ENABLED; the code default stays off). On by default in the template. The consumer always runs and drains the queue, so switching this off strands nothing. See docs/job-size-policy.md.')
param coreLaneEnabled bool = true
@description('Seconds a closed upload intake stays open to the next selection of the chain, and how long Vision release waits for it (WAVE_COALESCE_HOLD_SECONDS). Several selections inside the hold share one wave, so cluster and index pay their per-wave setup once. 0 = one wave per closed intake. Default 90: matches the code default, so a template deploy changes nothing.')
@minValue(0)
@maxValue(3600)
param waveCoalesceHoldSeconds int = 90

@description('A wave with this many accepted files takes no further selections (WAVE_COALESCE_MAX_FILES). Default 4000: matches the code default.')
@minValue(1)
param waveCoalesceMaxFiles int = 4000

@description('A chain stops joining the same wave this many seconds after its first close (WAVE_COALESCE_MAX_SECONDS); bounds how long early files wait for Vision. Default 900: matches the code default.')
@minValue(1)
param waveCoalesceMaxSeconds int = 900
@description('Carry a small browser metadata packet (under 16 KB) in the photo\'s table row instead of a separate blob write (UPLOAD_METADATA_INLINE_ENABLED). Larger packets and videos keep the blob. Default true in the template (the code default stays false).')
param uploadMetadataInlineEnabled bool = true
@description('Let the browser write the thumbnail and preview once, at the final derived/v1 name, through a create-only SAS, so the server records a receipt instead of re-uploading both (IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED). Default true in the template (the code default stays false).')
param directDerivativeUploadEnabled bool = true

@description('Group-commit cluster decisions and write the people, members and face stamps of each page in coalesced Table transactions instead of per face (WAVE_CLUSTER_PAGE_APPLY_ENABLED). Default true in the template (the code default stays false).')
param waveClusterPageApplyEnabled bool = true

@description('Read the face and embedding partitions on a background thread during the cluster cold scan so SDK paging overlaps the consumer (PEOPLE_FAISS_COLD_READAHEAD_ENABLED). Default true: matches the code default, so a template deploy changes nothing.')
param peopleFaissColdReadaheadEnabled bool = true

@description('Upload app: maximum replicas. Live QA value after the 2026-11-22 portal change.')
@minValue(1)
@maxValue(30)
param uploadMaxReplicas int = 2

@description('Vision: intra-op threads per model call (IPWORK_MODEL_THREADS), also the OMP/OpenBLAS thread caps. Keep 1: measured 2026-11-26 at 2 vCPU with IPWORKER_CONCURRENCY=5, 2 threads cost about 22% of files per hour and 40% more CPU per file, because the cores are already about 84% busy across the concurrent source threads. Raise only together with more vCPU, after a live test.')
@minValue(1)
@maxValue(16)
param visionModelThreads int = 1

@description('Skip the library source-revision publication for face writes whose replaced row and new row are both unowned (LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT). Today every upload face batch changes the revision, which invalidates the live FAISS checkpoint and any carried-forward wave baseline. Assigned, curated or rejected faces still publish. Default true in the template (the code default stays false).')
param libraryRevisionUnownedFaceWritesExempt bool = true

@description('Create the library of an account that joins by invite already active (INVITEE_LIBRARY_ACTIVE). Default false: it starts stopped (view-only) until the platform admin resumes it.')
param inviteeLibraryActive bool = false

@description('Enable qualified wave execution after certificate seeding; fresh installs use deploy/fresh_wave.py.')
param enableWaveExecution bool = true
@description('Enroll newly created empty libraries only. Existing libraries never change ownership.')
param enableNewWaveLibraries bool = true
@description('Exact-image capability ID. Fresh wave activation requires the seeded release certificate; never leave empty.')
param waveCapabilityId string = 'e82de075268b2408d82069516e7965a28310e57b451f8da619578028e612beb6'

@description('Earlier release certificates this release may replace in place (set by the release pin job).')
param waveCompatibleCapabilities string = 'd3731e384f7ec251d483a8157afd944d9f619dce6895aa94a8b3c4abba90acd3,a4bedd56d4e11845fcc508835e8ffa718cede50dbd131d1bdbf62db494488a07,2915cde222707484d07b4bd4f3a622084c04c8b4368e7d198441776db3c0ff9f,fba186c70acefd27b10dc6fc3c734cf1a73ff2d321cc7644bedae051fb984386,e0521fde8577a8c149754955004f6e22cc60adeb32414a581ecbebc2d551c935,b61d1e1d0054d9713e04c5791ae1646973bef0f01fc4ddb7b476e8ec8b0b4a66,91667b560711ecdd301cbad80767fdc0d1ed5322bb1a808339df383b8b1e6580,53f37475f4b656b3589f77262f1ec9c723902f7e6f7311ebeae73feefc571a49'
@description('Source commit of the pinned release (set by the release pin job).')
param waveSourceCommit string = '4438616a2a58b390deaea10bd2ed8f71196eee51'
@description('Fresh-install preparation only: block upload intake and run certificate seeding as a manual recovery job. Activate only after that job succeeds.')
param waveBootstrapPending bool = false
@description('Have Vision encode a text vector of each photo description while processing (about 126 ms per photo). Off by default: search ranks on the image vector and the indexes rebuild any text vector they need.')
param semanticTextEmbeddingEnabled bool = false
@description('Serve gallery pages from each library database (tile rows) instead of one table read per photo. On by default; settled photos only, and a photo changed on the serving replica in the last 10 minutes is read live. Libraries built before this release must rebuild their database first.')
param galleryPagesFromDb bool = true

@description('Skip the startup table/queue/container "create if not exists" calls on boots of an image that already ran them (recorded in the config table per image). Turn off to run them on every boot, for example after deleting a table by hand.')
param startupProvisioningMarker bool = true

@description('Libraries with more photos than this are paged from the server instead of downloading the whole-library sort index first (about 190 B per photo compressed, which a slow connection waits for before the first photo shows). Applies to the core role. 0 turns it off, which keeps the download for every library below the built-in 200,000-row limit.')
param sortIndexClientMaxRows int = 10000


@description('Enable managed WebSocket index-ready notifications. Adds a Free-tier Web PubSub unit (20 concurrent connections, 20,000 messages/day); browsers beyond the cap, and any outage, fall back to polling.')
param enableIndexPush bool = true

@description('Publish the sort, access and search catalogs for an upload wave by merging only the wave\'s photos into the previous artifacts instead of rebuilding them from a full library scan. Every tenth sort/access publish and any search publish that cannot fit one delta stay full. Off by default; applies to the index worker.')
param waveIncrementalPublish bool = false

@description('Custom domain (e.g. example.com). Empty keeps the Azure-provided addresses. When set, the apps are served at app., api., upload., indexer., recovery. and archive. under it.')
param customDomain string = ''
@description('Custom-domain deployment phase. false: add the hostnames unbound and create the free managed certificates (the DNS records must already exist). true: bind the certificates. Deploy once with false, then again with true.')
param customDomainBind bool = false

@description('Send email (password recovery, invitations) from your own domain, e.g. example.com or mail.example.com. Empty keeps the Azure-managed sender. Phase 1 creates the domain in Azure Communication Services and outputs the DNS records to add; once they are verified, deploy again with emailCustomDomainLink true.')
param emailCustomDomain string = ''
@description('Email domain phase. false: create the domain and output its DNS records. true: link the verified domain and send from DoNotReply@<emailCustomDomain>.')
param emailCustomDomainLink bool = false

@description('Only accept traffic that comes through Cloudflare: the apps allow only Cloudflare IPv4 ranges at the ingress. Turn on after the custom domain works behind the proxy. Direct hits on the Azure addresses are then refused.')
param restrictToCloudflare bool = false
@description('Shared secret that a Cloudflare Transform Rule adds as the X-Origin-Auth request header; the apps refuse requests without it. Empty disables the check. Letters, digits, dash and underscore only.')
@secure()
param originAuthSecret string = ''

@description('Secret used to sign login sessions. Always auto-generated fresh at deploy time -- intentionally not persisted. Every deployment therefore signs out all existing sessions (by design: simplest and safest default). What matters is that every app which validates these tokens restarts on the SAME new value together -- see revisionSuffix below -- so a login right after a deploy finishes always works.')
@secure()
param sessionSecretParam string = '${newGuid()}${newGuid()}'

// Forces every session-token-validating app (core/upload/indexer/recovery/
// archive) onto a fresh revision on every deployment, in lockstep with
// sessionSecretParam above. Container Apps only re-reads secret values into
// a container's env at container start, and changing a secret's value alone
// (unlike template/image changes) does NOT trigger a new revision on its
// own -- so without this, a redeploy could leave some of those apps' already-
// warm replicas running the OLD secret indefinitely while others pick up the
// new one, breaking logins unpredictably instead of just once, cleanly, at
// deploy time.
param deployRevisionTag string = toLower(uniqueString(newGuid()))

@description('Name of an existing Log Analytics workspace (in this resource group) to send Container Apps logs to. Leave blank (the one-click-deploy default) for no log destination -- opt in only where you have provisioned a workspace, since it is a separate billable resource.')
param logAnalyticsWorkspaceName string = ''

@description('Create a Log Analytics workspace (<appName>-logs, 30-day retention, pay-per-GB) and send Container Apps logs to it. Ignored when logAnalyticsWorkspaceName names an existing workspace.')
param enableLogAnalytics bool = false

@description('Serve shared albums from a static snapshot on the storage account first. Requires the storage static website to be enabled (deploy/enable-share-snapshot.sh).')
param enableShareSnapshot bool = true

@description('Optional public origin for shared-album links, e.g. https://s.example.com, served by the Cloudflare Worker in deploy/cloudflare-worker-share. Empty keeps links on the storage static-website address. Existing storage-address links keep working either way.')
param shareSnapshotPublicUrl string = ''

@description('Enable a blob lifecycle policy that auto-tiers full-resolution originals ("images/" container) and cached and server-published previews ("thumbnails/preview/", "thumbnails/derived/v1/") down to Cool then Cold as they go unviewed, to cut storage cost on libraries that mostly hold older, rarely-opened photos. Keyed off last-access time (not upload date), so a photo someone keeps revisiting stays Hot. Small thumbnails and album covers are deliberately excluded -- they are read on every gallery/album page load, so the per-operation cost of a cooler tier would outweigh the storage savings.')
param enableBlobLifecycleManagement bool = true

@description('Days with no read access before an original/preview blob tiers Hot -> Cool.')
param blobCoolAfterDays int = 30

@description('Days with no read access before an original/preview blob tiers Cool -> Cold. Must be greater than blobCoolAfterDays.')
param blobColdAfterDays int = 90

var suffix = uniqueString(resourceGroup().id)
var sessionSecret = sessionSecretParam
var storageAccountName = take(toLower(replace('${appName}${suffix}', '-', '')), 24)
// Preserve the full unique suffix within the 24-character account-name limit.
var workerCacheStorageAccountName = 'workercache${uniqueString(resourceGroup().id, appName)}'

var environmentName = '${appName}-env'
var coreAppName = '${appName}-core'
var webAppName = '${appName}-web'
var clusterAppName = '${appName}-cluster'
var visionAppName = '${appName}-vision'
var indexerAppName = '${appName}-indexer'
var indexWorkerAppName = '${appName}-index-worker'
var uploadAppName = '${appName}-upload'
var recoveryAppName = '${appName}-recovery'
var archiveAppName = '${appName}-archive'
// Only deploy vision (and grant it storage access) when the deployment
// actually needs it -- in 'browser' mode (the default) it would just sit
// scaled to zero forever, so skip provisioning it at all.
// Secrets cannot be empty or read back; in upgrade mode this is never used (OWNER_SEED_DISABLED).
var ownerPasswordSecret = upgradeExisting ? 'upgrade-${uniqueString(resourceGroup().id, appName)}' : adminPassword

// Built-in role definition IDs for storage data-plane access.
var roleBlobContributor = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var roleTableContributor = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
var roleQueueContributor = '974c5e8b-45b9-4653-ba55-5f855dd0fb88'
var roleBlobDelegator = 'db58b8e5-c6ad-4a2a-8342-4190687cbf4a'
var storageRoleIds = [
  roleBlobContributor
  roleTableContributor
  roleQueueContributor
  roleBlobDelegator
]

// ---------------------------------------------------------------------------
// Custom domain: free Azure managed certificates on the Consumption plan.
// A managed certificate can only be created once its hostname is on the app,
// and the app can only bind it afterwards, hence the two phases. The binding
// refers to the certificate by id string (not symbol) so the template has no
// cycle; the certificates depend on the apps instead.
var customDomainEnabled = !empty(customDomain)
var customHostLabels = {
  web: 'app'
  core: 'api'
  upload: 'upload'
  indexer: 'indexer'
  recovery: 'recovery'
  archive: 'archive'
}
var customDomainConfig = toObject(items(customHostLabels), entry => entry.key, entry => customDomainEnabled ? [
  {
    name: '${entry.value}.${customDomain}'
    bindingType: customDomainBind ? 'SniEnabled' : 'Disabled'
    certificateId: customDomainBind ? '${managedEnvironment.id}/managedCertificates/cert-${entry.key}' : null
  }
] : [])
var corePublicUrl = customDomainEnabled ? 'https://${customHostLabels.core}.${customDomain}' : 'https://${core.properties.configuration.ingress.fqdn}'
var uploadPublicUrl = customDomainEnabled ? 'https://${customHostLabels.upload}.${customDomain}' : 'https://${upload.properties.configuration.ingress.fqdn}'
var indexerPublicUrl = customDomainEnabled ? 'https://${customHostLabels.indexer}.${customDomain}' : 'https://${indexer.properties.configuration.ingress.fqdn}'
var recoveryPublicUrl = customDomainEnabled ? 'https://${customHostLabels.recovery}.${customDomain}' : 'https://${recovery.properties.configuration.ingress.fqdn}'
var archivePublicUrl = customDomainEnabled ? 'https://${customHostLabels.archive}.${customDomain}' : 'https://${archive.properties.configuration.ingress.fqdn}'

// ---------------------------------------------------------------------------
// Origin lockdown: refuse traffic that did not come through Cloudflare.
// Layer 1 is an ingress allowlist of Cloudflare's IPv4 ranges
// (https://www.cloudflare.com/ips-v4/; refresh if Cloudflare changes them).
// Layer 2 is a shared header secret, because other Cloudflare customers share
// those ranges. Internal service calls send the header too.
var cloudflareIpv4Ranges = [
  '173.245.48.0/20'
  '103.21.244.0/22'
  '103.22.200.0/22'
  '103.31.4.0/22'
  '141.101.64.0/18'
  '108.162.192.0/18'
  '190.93.240.0/20'
  '188.114.96.0/20'
  '197.234.240.0/22'
  '198.41.128.0/17'
  '162.158.0.0/15'
  '104.16.0.0/13'
  '104.24.0.0/14'
  '172.64.0.0/13'
  '131.0.72.0/22'
]
var cloudflareIpRules = [for (range, i) in cloudflareIpv4Ranges: {
  name: 'cloudflare-${i}'
  description: 'Cloudflare'
  ipAddressRange: range
  action: 'Allow'
}]
var ingressIpRestrictions = restrictToCloudflare ? cloudflareIpRules : []
var originAuthSecrets = empty(originAuthSecret) ? [] : [
  { name: 'origin-auth-secret', value: originAuthSecret }
]
var originAuthEnv = empty(originAuthSecret) ? [] : [
  { name: 'ORIGIN_AUTH_SECRET', secretRef: 'origin-auth-secret' }
]

// Web URL is predicted from the environment's default domain so the
// core API can reference it without a circular dependency.
var webUrl = customDomainEnabled ? 'https://${customHostLabels.web}.${customDomain}' : 'https://${webAppName}.${managedEnvironment.properties.defaultDomain}'

// ---------------------------------------------------------------------------
// Azure Communication Services — email for password recovery.
// Uses an Azure-managed sender domain (donotreply@<generated>.azurecomm.net),
// so there is NO DNS to configure. The backend sends via the connection string.
// ---------------------------------------------------------------------------
resource emailService 'Microsoft.Communication/emailServices@2023-04-01' = {
  name: '${appName}-email'
  location: 'global'
  properties: {
    dataLocation: emailDataLocation
  }
}

resource emailDomain 'Microsoft.Communication/emailServices/domains@2023-04-01' = {
  parent: emailService
  name: 'AzureManagedDomain'
  location: 'global'
  properties: {
    domainManagement: 'AzureManaged'
    userEngagementTracking: 'Disabled'
  }
}

// Gives the default DoNotReply@<managed-domain> sender a friendly display
// name, so recipient inboxes show "Keepsake" instead of the raw "DoNotReply"
// local-part (ACS has no display-name field on the send API itself — this
// sub-resource is the only place it can be set).
resource emailSenderUsername 'Microsoft.Communication/emailServices/domains/senderUsernames@2023-04-01' = {
  parent: emailDomain
  name: 'DoNotReply'
  properties: {
    username: 'DoNotReply'
    displayName: 'Keepsake'
  }
}

// Optional own-domain sender. Customer-managed domains must be verified (DNS
// records, then an initiateVerification call per record type) before they can
// be linked, hence the two phases; the managed domain stays linked as a fallback.
var emailCustomDomainEnabled = !empty(emailCustomDomain)

resource emailCustomDomainResource 'Microsoft.Communication/emailServices/domains@2023-04-01' = if (emailCustomDomainEnabled) {
  parent: emailService
  name: emailCustomDomain
  location: 'global'
  properties: {
    domainManagement: 'CustomerManaged'
    userEngagementTracking: 'Disabled'
  }
}

resource emailCustomSenderUsername 'Microsoft.Communication/emailServices/domains/senderUsernames@2023-04-01' = if (emailCustomDomainEnabled) {
  parent: emailCustomDomainResource
  name: 'DoNotReply'
  properties: {
    username: 'DoNotReply'
    displayName: 'Keepsake'
  }
}

resource communicationService 'Microsoft.Communication/communicationServices@2023-04-01' = {
  name: communicationServiceName
  location: 'global'
  properties: {
    dataLocation: emailDataLocation
    linkedDomains: emailCustomDomainEnabled && emailCustomDomainLink ? [ emailDomain.id, emailCustomDomainResource.id ] : [ emailDomain.id ]
  }
}

// Sender address: the custom domain once linked, else the auto-provisioned managed domain.
var acsSenderAddress = emailCustomDomainEnabled && emailCustomDomainLink ? 'DoNotReply@${emailCustomDomain}' : 'DoNotReply@${emailDomain.properties.fromSenderDomain}'
var acsConnectionString = communicationService.listKeys().primaryConnectionString

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  sku: {
    name: 'Standard_LRS'
  }
  kind: 'StorageV2'
  properties: {
    accessTier: 'Hot'
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    allowBlobPublicAccess: false
    defaultToOAuthAuthentication: true
    // The app authenticates to storage exclusively via managed identity and
    // user-delegation SAS, so account/shared keys are never needed. Disabling
    // them removes an entire class of credential-leak risk.
    allowSharedKeyAccess: false
  }
}

resource workerCacheStorage 'Microsoft.Storage/storageAccounts@2025-06-01' = {
  name: workerCacheStorageAccountName
  location: location
  sku: {
    name: 'Standard_LRS'
  }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    allowBlobPublicAccess: false
    // ACA's AzureFile SMB mount requires an account key. Isolate this explicit
    // exception from photo/metadata storage, which keeps shared keys disabled.
    allowSharedKeyAccess: true
  }
}

resource workerFileService 'Microsoft.Storage/storageAccounts/fileServices@2025-06-01' = {
  parent: workerCacheStorage
  name: 'default'
  properties: {}
}

resource workerCheckpointShare 'Microsoft.Storage/storageAccounts/fileServices/shares@2025-06-01' = {
  parent: workerFileService
  name: 'faiss-checkpoints'
  properties: {
    enabledProtocols: 'SMB'
    shareQuota: clusterFileShareQuotaGiB
  }
}

// Lifecycle directory/notices have no scaler. Core reads on user traffic.
resource uploadSessionTableService 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {}
}
resource uploadSessionsTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: uploadSessionTableService
  name: 'photouploadsessions'
  properties: {}
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    // The browser uploads files directly to blob storage via a SAS URL, so the
    // blob endpoint must allow cross-origin PUT/OPTIONS from the web app only.
    cors: {
      corsRules: [
        {
          allowedOrigins: customDomainEnabled ? [ webUrl, 'https://${webAppName}.${managedEnvironment.properties.defaultDomain}' ] : [ webUrl ]
          allowedMethods: [ 'GET', 'HEAD', 'PUT', 'OPTIONS', 'POST' ]
          allowedHeaders: [ '*' ]
          exposedHeaders: [ '*' ]
          maxAgeInSeconds: 3600
        }
      ]
    }
    // Soft delete: a deleted or overwritten blob/container stays recoverable for
    // two weeks, so a bug or a compromised credential can't destroy photos
    // irreversibly.
    deleteRetentionPolicy: {
      enabled: true
      days: 14
    }
    containerDeleteRetentionPolicy: {
      enabled: true
      days: 14
    }
    // Powers the blob lifecycle policy below: without this, tierToCool/tierToCold
    // can only key off last-modification time (effectively upload date), which
    // would age out an original a user still opens regularly.
    lastAccessTimeTrackingPolicy: enableBlobLifecycleManagement ? {
      enable: true
      name: 'AccessTimeTracking'
      trackingGranularityInDays: 1
      blobType: [ 'blockBlob' ]
    } : null
  }
}

resource containers 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = [
  for name in ['images', 'thumbnails', 'covers']: {
    parent: blobService
    name: name
    properties: {
      publicAccess: 'None'
    }
  }
]

// Originals and cached previews are large and mostly re-read only when someone
// revisits an old photo; thumbnails/covers are small and hit on every
// gallery/album render, so are deliberately left out of this policy (see
// enableBlobLifecycleManagement's @description). Storage-account-wide `images/`
// prefixMatch covers every account since blob names never repeat the container
// name; `thumbnails/preview/` targets only the preview sub-prefix inside the
// thumbnails container (storage_utils.py's `preview/<name>.jpg` blob naming),
// leaving root-level thumbnail blobs in that same container untouched.
resource blobLifecyclePolicy 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = if (enableBlobLifecycleManagement) {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'ageOutOriginals'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: [ 'blockBlob' ]
              prefixMatch: [ 'images/' ]
            }
            actions: {
              baseBlob: {
                tierToCool: { daysAfterLastAccessTimeGreaterThan: blobCoolAfterDays }
                tierToCold: { daysAfterLastAccessTimeGreaterThan: blobColdAfterDays }
              }
            }
          }
        }
        {
          name: 'ageOutPreviews'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: [ 'blockBlob' ]
              prefixMatch: [ 'thumbnails/preview/' ]
            }
            actions: {
              baseBlob: {
                tierToCool: { daysAfterLastAccessTimeGreaterThan: blobCoolAfterDays }
                tierToCold: { daysAfterLastAccessTimeGreaterThan: blobColdAfterDays }
              }
            }
          }
        }
        // Server-published derivatives are named
        // thumbnails/derived/v1/<scope>/<key>/<kind>/<hash>.jpg (processing_artifacts.py),
        // where <scope>/<key> are hashes, so `<kind>` (preview vs thumbnail) is a
        // middle segment that prefixMatch cannot target. The narrowest usable prefix
        // therefore also covers derived thumbnails (~2.6 KB each, <1% of the bytes).
        // That is acceptable: tiering keys off last access, so a thumbnail that is
        // still rendered stays Hot, and one idle for blobCoolAfterDays is by
        // definition not on the gallery's hot path. Blob index tags were rejected:
        // they would need a write-time code change and could not tier the existing
        // derived previews (already written untagged).
        {
          name: 'ageOutDerivedPreviews'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: [ 'blockBlob' ]
              prefixMatch: [ 'thumbnails/derived/v1/' ]
            }
            actions: {
              baseBlob: {
                tierToCool: { daysAfterLastAccessTimeGreaterThan: blobCoolAfterDays }
                tierToCold: { daysAfterLastAccessTimeGreaterThan: blobColdAfterDays }
              }
            }
          }
        }
      ]
    }
  }
  dependsOn: [
    blobService
  ]
}

// 2026-08-30: linked ad-hoc via `az containerapp env update
// --logs-destination log-analytics` to debug the live 50GB/5827-file
// benchmark run's upload-endpoint phase timings -- that CLI-only linkage
// got silently wiped on the very next `az deployment group create` (this
// resource block's own properties: {} overwrote it back to no destination),
// costing real time chasing a "logging still isn't appearing" false lead
// before finding the actual cause. Declared here (opt-in via
// logAnalyticsWorkspaceName) instead of trusting an out-of-band CLI change
// to survive a future full-template deployment.
resource logAnalyticsWorkspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = if (!empty(logAnalyticsWorkspaceName)) {
  name: logAnalyticsWorkspaceName
}

var createLogWorkspace = enableLogAnalytics && empty(logAnalyticsWorkspaceName)
resource createdLogWorkspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = if (createLogWorkspace) {
  name: '${appName}-logs'
  location: location
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

// Email delivery logs (send + delivered/bounced/suppressed status) so a message ACS
// accepted but the recipient never got can be traced. Needs the Log Analytics workspace.
resource emailDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (createLogWorkspace || !empty(logAnalyticsWorkspaceName)) {
  name: 'email-delivery'
  scope: communicationService
  properties: {
    workspaceId: empty(logAnalyticsWorkspaceName) ? createdLogWorkspace.id : logAnalyticsWorkspace.id
    logs: [
      { category: 'EmailSendMailOperational', enabled: true }
      { category: 'EmailStatusUpdateOperational', enabled: true }
    ]
  }
}

resource managedEnvironment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: environmentName
  location: location
  properties: (empty(logAnalyticsWorkspaceName) && !createLogWorkspace) ? {} : {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: empty(logAnalyticsWorkspaceName) ? createdLogWorkspace.properties.customerId : logAnalyticsWorkspace.properties.customerId
        sharedKey: empty(logAnalyticsWorkspaceName) ? createdLogWorkspace.listKeys().primarySharedKey : logAnalyticsWorkspace.listKeys().primarySharedKey
      }
    }
  }
}

resource customDomainCerts 'Microsoft.App/managedEnvironments/managedCertificates@2024-03-01' = [for entry in items(customHostLabels): if (customDomainEnabled) {
  parent: managedEnvironment
  name: 'cert-${entry.key}'
  location: location
  properties: {
    subjectName: '${entry.value}.${customDomain}'
    domainControlValidation: 'CNAME'
  }
  dependsOn: [ web, core, upload, indexer, recovery, archive ]
}]

resource workerCheckpointStorage 'Microsoft.App/managedEnvironments/storages@2025-01-01' = {
  parent: managedEnvironment
  name: 'faiss-checkpoints'
  properties: {
    azureFile: {
      accessMode: 'ReadWrite'
      accountName: workerCacheStorage.name
      // Resolve only during deployment, directly into the mount resource:
      // never expose the account key in outputs or container environment.
      accountKey: workerCacheStorage.listKeys().keys[0].value
      shareName: workerCheckpointShare.name
    }
  }
}

// Managed WebSockets keep long-lived browser connections off Flask request threads.
resource indexPush 'Microsoft.SignalRService/webPubSub@2024-03-01' = if (enableIndexPush) {
  name: '${appName}-index-events'
  location: location
  // Free tier on purpose: polling covers anything beyond its caps, so a paid unit isn't worth it.
  sku: { name: 'Free_F1', tier: 'Free', capacity: 1 }
  properties: {
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
    tls: { clientCertEnabled: false }
  }
}

// Shared backend/worker environment variables.
// The image the core app runs: its own slimmer image when one is set, else the shared backend image.
var coreAppImage = empty(coreRoleImage) ? coreImage : coreRoleImage

var backendEnv = [
  { name: 'WAVE_CLUSTER_LIVE_FACE_PREFETCH_ENABLED', value: waveClusterLiveFacePrefetchEnabled ? 'true' : 'false' }
  { name: 'WAVE_CLUSTER_EMBEDDING_PREFETCH_ENABLED', value: waveClusterEmbeddingPrefetchEnabled ? 'true' : 'false' }
  { name: 'PEOPLE_FAISS_COLD_READAHEAD_ENABLED', value: peopleFaissColdReadaheadEnabled ? 'true' : 'false' }
  { name: 'WAVE_CLUSTER_BASELINE_SHADOW_ENABLED', value: waveClusterBaselineShadowEnabled ? 'true' : 'false' }
  { name: 'WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED', value: waveClusterBaselineCarryForwardEnabled ? 'true' : 'false' }
  { name: 'WRITE_BEHIND_ENABLED', value: writeBehindEnabled ? 'true' : 'false' }
  { name: 'WRITE_BEHIND_COALESCE_MAX_NAMES', value: string(writeBehindCoalesceMaxNames) }
  { name: 'QUEUED_JOB_STALE_MINUTES', value: string(queuedJobStaleMinutes) }
  { name: 'LIBRARY_CLAIM_LEASE_SECONDS', value: string(libraryClaimLeaseSeconds) }
  { name: 'CORE_LANE_ENABLED', value: coreLaneEnabled ? 'true' : 'false' }
  { name: 'WAVE_COALESCE_HOLD_SECONDS', value: string(waveCoalesceHoldSeconds) }
  { name: 'WAVE_COALESCE_MAX_FILES', value: string(waveCoalesceMaxFiles) }
  { name: 'WAVE_COALESCE_MAX_SECONDS', value: string(waveCoalesceMaxSeconds) }
  { name: 'UPLOAD_METADATA_INLINE_ENABLED', value: uploadMetadataInlineEnabled ? 'true' : 'false' }
  { name: 'IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED', value: directDerivativeUploadEnabled ? 'true' : 'false' }
  { name: 'WAVE_CLUSTER_PAGE_APPLY_ENABLED', value: waveClusterPageApplyEnabled ? 'true' : 'false' }
  { name: 'LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', value: libraryRevisionUnownedFaceWritesExempt ? 'true' : 'false' }
  { name: 'INVITEE_LIBRARY_ACTIVE', value: inviteeLibraryActive ? 'true' : 'false' }
  { name: 'SEMANTIC_TEXT_EMBEDDING_ENABLED', value: semanticTextEmbeddingEnabled ? 'true' : 'false' }
  { name: 'UPLOAD_WAVE_BOOTSTRAP_PENDING', value: waveBootstrapPending ? 'true' : 'false' }
  { name: 'UPLOAD_WAVE_EXECUTION_ENABLED', value: enableWaveExecution ? 'true' : 'false' }
  { name: 'UPLOAD_WAVE_NEW_LIBRARIES_ENABLED', value: enableNewWaveLibraries ? 'true' : 'false' }
  { name: 'UPLOAD_WAVE_SOURCE_COMPLETION_ENABLED', value: (enableWaveExecution || enableNewWaveLibraries) ? 'true' : 'false' }
  { name: 'PROCESSING_GENERATION_ENFORCEMENT_ENABLED', value: (enableWaveExecution || enableNewWaveLibraries) ? 'true' : 'false' }
  { name: 'UPLOAD_WAVE_CAPABILITY_ID', value: waveCapabilityId }
  { name: 'UPLOAD_WAVE_COMPATIBLE_CAPABILITIES', value: waveCompatibleCapabilities }
  { name: 'UPLOAD_WAVE_SOURCE_COMMIT', value: waveSourceCommit }
  // One-click deployments: a brand-new library has nothing to protect, so the first boot on never-used
  // storage seeds the certificate for these two images (see backend/wave_bootstrap.py auto_seed).
  { name: 'UPLOAD_WAVE_CORE_IMAGE', value: coreImage }
  { name: 'UPLOAD_WAVE_CORE_ROLE_IMAGE', value: coreRoleImage }
  { name: 'STARTUP_PROVISIONING_MARKER', value: startupProvisioningMarker ? 'true' : 'false' }
  { name: 'UPLOAD_WAVE_VISION_IMAGE', value: visionImage }
  { name: 'UPLOAD_WAVE_AUTO_BOOTSTRAP', value: (enableNewWaveLibraries && !waveBootstrapPending) ? 'true' : 'false' }

  { name: 'INDEX_EVENTS_ENDPOINT', value: enableIndexPush ? 'https://${indexPush!.properties.hostName}' : '' }
  { name: 'INDEX_MAINTENANCE_QUEUE_NAME', value: 'photostore-index-maintenance' }
  { name: 'INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME', value: 'photostore-index-maintenance-deferred' }
  { name: 'IPWORKER_DEFERRED_QUEUE_NAME', value: 'photostore-ipwork-deferred' }
  // Deferred deliveries round up to this wall-clock grid so one replica activation drains several.
  { name: 'WAKE_DELAY_ALIGN_SECONDS', value: '30' }
  { name: 'INDEX_BUILD_ROLES', value: 'index-worker' }
  // Inline merge (see backend/inline_index_merge.py): lets `core` finish a
  // small CRUD-triggered people/albums/sort/access rebuild itself, through a
  // bounded local queue, instead of always waking the dedicated index-worker
  // role. Only takes effect on APP_ROLE=core regardless of this flag's value
  // elsewhere. Enabled 2026-10-31 after the TOCTOU/newer-signal/delay-gating
  // fixes from the code review landed (see git history); requires a built
  // image containing inline_index_merge.py to actually do anything.
  { name: 'INLINE_INDEX_MERGE_ENABLED', value: 'true' }
  { name: 'INLINE_INDEX_MERGE_WORKERS', value: '2' }
  { name: 'INLINE_INDEX_MERGE_QUEUE_SIZE', value: '32' }
  { name: 'INLINE_INDEX_MERGE_MAX_ROWS', value: '5000' }
  { name: 'INLINE_INDEX_MERGE_BACKSTOP_DELAY_SECONDS', value: '20' }
  { name: 'STORAGE_ACCOUNT_NAME', value: storageAccountName }
  { name: 'USE_MANAGED_IDENTITY', value: 'true' }
  // 'sas': browsers fetch media straight from blob storage via short-lived
  // read SAS URLs. Proxying media bytes through the backend was the largest
  // compute cost in the deployment.
  { name: 'MEDIA_URL_MODE', value: 'sas' }
  { name: 'MAX_UPLOAD_FILE_BYTES', value: '5368709120' }
  { name: 'BLOB_IMAGE_CONTAINER', value: 'images' }
  { name: 'BLOB_THUMBNAIL_CONTAINER', value: 'thumbnails' }
  { name: 'BLOB_COVER_CONTAINER', value: 'covers' }
  { name: 'METADATA_TABLE', value: 'photometadata' }
  { name: 'ALBUMS_TABLE', value: 'photoalbums' }
  { name: 'PUBLIC_ALBUM_ATTEMPTS_TABLE', value: 'publicalbumattempts' }
  { name: 'ALLOWED_ORIGINS', value: '*' }
  { name: 'AUTH_REQUIRED', value: 'true' }
  { name: 'AUTH_MODE', value: 'password' }
  { name: 'OWNER_EMAIL', value: adminEmail }
  { name: 'OWNER_SEED_DISABLED', value: upgradeExisting ? 'true' : 'false' }
  { name: 'ACS_SENDER_ADDRESS', value: acsSenderAddress }
  { name: 'PUBLIC_APP_BASE_URL', value: webUrl }
  { name: 'SPA_BASE_URL', value: webUrl }
  // The storage static-website origin that serves shared-album snapshots; empty disables the feature.
  { name: 'SHARE_SNAPSHOT_WEB_URL', value: enableShareSnapshot ? storage.properties.primaryEndpoints.web : '' }
  { name: 'SHARE_SNAPSHOT_PUBLIC_URL', value: enableShareSnapshot ? shareSnapshotPublicUrl : '' }
  { name: 'AZURE_SUBSCRIPTION_ID', value: subscription().subscriptionId }
  { name: 'BROWSER_UPLOAD_PREPARATION', value: browserUploadPreparation ? 'true' : 'false' }
  { name: 'IPWORK_REUSE_PREVIEW', value: browserUploadPreparation ? 'true' : 'false' }
  { name: 'IPWORK_REUSE_EXIF', value: browserUploadPreparation ? 'true' : 'false' }
  { name: 'IPWORK_REUSE_METADATA_PACKET', value: browserUploadPreparation ? 'true' : 'false' }
  { name: 'IPWORK_SHARED_DECODE', value: browserUploadPreparation ? 'true' : 'false' }
  // v3 drops the 128-d face-api descriptor concatenated onto ArcFace's 512-d
  // output (it diluted ArcFace's signal) and 5-point-landmark-aligns the crop
  // fed to ArcFace instead of using a plain padded box. v2 stays in the
  // backend's allowed-versions set (FACE_CLUSTER_LEGACY_HYBRID_VERSION in
  // backend/app.py) so already-processed v2 faces keep clustering fine while
  // the library re-embeds via the self-healing stale-version re-embed.
  // -guarded (2026-07-31): same v3 pipeline, but cropFaceCanvas now rejects a
  // geometrically-implausible 5-point solve and falls back instead of
  // trusting it, plus each face is tagged with which alignment tier it got
  // (alignmentMethod). Old v3 stays allowed
  // (FACE_CLUSTER_LEGACY_ALIGNED_V3_VERSION) so it keeps clustering during
  // the transition.
  // -diag (2026-07-31, same day): real-world testing found alignmentMethod
  // ='none' on 100% of faces post-guard, with zero visibility into why,
  // because detectFaceLandmarks silently swallowed its own errors. Removed
  // that catch and added alignmentFailureReason to capture the real cause.
  // -fixed (2026-07-31, same day): -diag's captured error was
  // "faceapi_model_load_failed: No backend found in registry" --
  // loadFaceApiSession called tf.setBackend('cpu') without ever importing
  // '@tensorflow/tfjs-backend-cpu' (tfjs backends only self-register via that
  // import's side effect), silently relying on an unrelated init path (the
  // browser-AI tagging feature) to have already done it. Fixed by importing
  // it directly in loadFaceApiSession.
  // -fixed2 (2026-07-31, same day): -fixed got past that error but hit a new
  // one one layer deeper, again via alignmentFailureReason: "e.toFloat is
  // not a function". face-api.js's bundled code (built against
  // tfjs-core@1.7.0) calls legacy convenience cast methods removed from this
  // app's deduped tfjs-core@4.22.0 (only .cast(dtype) remains). Added a
  // one-time compat shim restoring toFloat/toInt/toBool as thin .cast()
  // wrappers (faceApiRuntime.ts).
  // -fixed3 (2026-07-31, same day): -fixed2's shim only covered casts; the
  // very next call in the same chain hit "e.as4D is not a function". Checked
  // directly: tfjs-core@4.22.0 removed essentially ALL chainable Tensor op
  // methods (257 of them), not just casts, in favor of top-level functional
  // calls. faceApiRuntime.ts now generically restores every tf.<op> as an
  // instance method forwarding to its top-level call, plus explicit mappings
  // for the few with no same-named equivalent (as1D..as5D -> tf.reshape,
  // resizeBilinear -> tf.image.resizeBilinear).
  // -fixed4 (2026-07-31, same day): -fixed3 was verified against a real
  // production crop before shipping, yet the real deploy still hit a 3rd
  // error: "Size(136) must match the product of shape" (an empty shape).
  // Isolated directly: as1D() is called with ZERO args in legacy usage
  // ("flatten to 1D, infer size"), unlike as2D..as5D which always take
  // explicit dims -- the generic shim forwarded the empty args array to
  // tf.reshape(this, []), targeting a scalar instead. Fixed by special-
  // casing as1D to reshape to [this.size].
  // -fixed5 (2026-07-31, same day): -fixed4 finally got real landmarks
  // end-to-end (no more crashes), but 24/25 faces landed on
  // alignmentMethod='landmark-2pt' rather than 'landmark-5pt'. The
  // ARC_FACE_MIN_SCALE/MAX_SCALE guard bounds (PhotoGallery.tsx) were
  // copied from the old 2-point path's different target-eye-distance
  // convention -- for the 5-point path's actual crop convention (padded
  // full face bbox, not tight eye-only), a geometrically correct solve
  // legitimately scores 0.08-0.25, so the guard rejected nearly every real
  // transform. Confirmed directly against 6 real production faces and
  // recalibrated to 0.03-0.6.
  // -fixed6 (2026-07-31, same day): real cross-photo testing on confirmed-
  // same-person faces showed the 2-point eye-only fallback actively hurts
  // matches -- mixing it with 5-point-aligned embeddings in the same
  // clustering pool scored near-zero similarity for genuinely identical
  // people, purely from the alignment-tier mismatch. Removed the 2-point
  // fallback from the browser pipeline entirely; backend
  // _face_embedding_allowed_for_clustering now also requires
  // alignmentMethod=='landmark-5pt'. One embedding quality tier in the
  // matching pool.
  // -fixed7 (2026-07-31, same day): -fixed6's guard (ARC_FACE_MAX_SCALE=0.6)
  // was too tight -- a confirmed-real, downward-tilted face measured 0.68
  // and was wrongly rejected. Raised to 0.9. REVERTED in -fixed8 below.
  // -fixed8 (2026-07-31, same day): -fixed7 was reverted. Real ArcFace
  // embedding testing (actual model inference via onnxruntime-node locally,
  // not just checking the transform's numbers look plausible) proved
  // 5-point alignment for that same downward-tilt case scored only
  // 0.19-0.28 same-person similarity -- WORSE than a plain unaligned crop
  // (0.56-0.68) or the 2-point eyes-only fallback (0.51-0.55). Forcing a
  // severely pitched face into a frontal template distorts it more than
  // leaving it alone. MAX_SCALE reverted to 0.6, and the 2-point fallback
  // (PhotoGallery.tsx cropFaceCanvas) is restored as a genuinely separate
  // quality tier, not a last resort. Backend
  // _face_embedding_allowed_for_clustering now accepts both landmark-5pt
  // and landmark-2pt; _build_people_recluster_plan clusters each tier in
  // its own DBSCAN pass with its own epsilon (PEOPLE_CLUSTER_EPS_2PT=0.60
  // for 2pt) and never compares the two tiers directly against each other
  // (cross-tier same-person comparisons measured 0.09-0.56 --
  // indistinguishable from noise). Still-open TODO: visually validate
  // ARC_FACE_5POINT_TEMPLATE's target coordinates against real aligned
  // crops.
  // -adaface1 (2026-07-31): swapped the embedding model (ArcFace resnet100
  // -> AdaFace IR-101/WebFace4M, MIT license). Even -fixed8's tier-aware
  // clustering can't fix a case where the pose gap is real, not an
  // alignment artifact: a confirmed same-person pair at a genuine
  // head-turn scored only 0.29 on ArcFace's best (5-point) tier.
  // Head-to-head on identical crops (onnxruntime-node harness): AdaFace
  // scored 0.68 on that pair vs ArcFace's 0.31, 0.82-0.85 on a
  // moderate-pose trio vs 0.56-0.67, while an easy frontal pair stayed
  // near ceiling for both (0.89 vs 0.86) -- the gain is concentrated in
  // hard-pose cases. Unlike every prior bump above, this is a different
  // model producing a different 512-d embedding space, not a different
  // alignment/guard behavior on the same one -- see the comment on
  // _face_embedding_allowed_versions() in backend/app.py for why no
  // ArcFace-family version carries forward this time (same dimension, but
  // not cosine-comparable). PEOPLE_CLUSTER_EPS/PEOPLE_MATCH_THRESHOLD below
  // are left as-is for now (untested on AdaFace's real distribution);
  // recalibrate from live data once the library has re-embedded, same as
  // every previous embedding-version bump.
  // -adaface1-fixed (2026-07-31, same day): -adaface1's rollout never took
  // effect. The browser reads the model URL from window.__APP_CONFIG__.
  // arcFaceModelUrl, injected at container start by docker-entrypoint.sh,
  // which falls back to the OLD arcface path unless
  // APP_CONFIG_ARC_FACE_MODEL_URL is set -- it wasn't pinned below, so the
  // browser kept loading the old ArcFace model despite the code/version
  // change. Confirmed directly: faces relabeled to -adaface1 post-deploy had
  // cosine similarities bit-identical (4 decimals, 4 pairs) to their
  // pre-swap ArcFace values. Fixed by adding the
  // APP_CONFIG_ARC_FACE_MODEL_URL pin on the frontend container app (below)
  // and correcting the Dockerfile/docker-entrypoint.sh hardcoded fallbacks.
  // Re-bumped rather than just fixing the config, since every face already
  // carries the -adaface1 label and the staleness check alone would never
  // trigger a real re-embed.
  { name: 'FACE_CLUSTER_EMBEDDING_VERSION', value: 'browser-adaface-ir101-v1-fixed' }
  { name: 'PEOPLE_CLUSTER_EPS_2PT', value: '0.60' }
  { name: 'FACE_CLUSTER_EMBEDDING_DIMENSIONS', value: '512' }
  { name: 'SUSPICIOUS_FACE_CONFIDENCE', value: '0.55' }
  // Lowered from 0.55 (2026-08-01): this was a hard reject floor calibrated for
  // the pre-YOLOv8n-face detector, never revisited after the swap. YOLO's own
  // detection threshold is 0.35 (yoloFaceDetectionRuntime.ts) and its real-world
  // confidence for genuine, visible faces was directly measured (onnxruntime
  // against actual uploaded bytes) at 0.43-0.57 for a batch of otherwise-normal
  // photos -- all of which this 0.55 floor was silently hard-rejecting into
  // face_status='no_data' with zero visibility. 0.55 also inverted the
  // function's own intended tiering: it sat ABOVE FACE_LOW_CONFIDENCE_REJECT_BELOW
  // (0.36), making the area/side-ratio "curtain false positive" soft-check in
  // _client_face_passes_quality_gate permanently unreachable dead code (the hard
  // floor always resolved the decision first). 0.30 restores min_store <
  // reject_below and comfortably accepts the measured real-face range.
  { name: 'FACE_MIN_STORE_CONFIDENCE', value: '0.30' }
  { name: 'FACE_LOW_CONFIDENCE_REJECT_BELOW', value: '0.36' }
  { name: 'FACE_LOW_CONFIDENCE_MAX_AREA_RATIO', value: '0.08' }
  { name: 'FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO', value: '0.42' }
  // Face clustering operating point — recalibrated 2026-07-31 against the real
  // browser-arcface-aligned-v3 (5-point aligned, ArcFace-only) similarity
  // distribution measured on live data after the v3 embedding rollout: the
  // different-people ceiling (same-photo pairs, p99) dropped from ~0.59 under
  // v2 to ~0.46 under v3, and the best genuine cross-day same-person
  // candidate found rose from 0.613 (v2) to 0.625 (v3) — a real widening of
  // the gap (~0.02 under v2 vs ~0.15-0.17 under v3). The previous pins
  // (eps=0.38/absMax=0.36/match=0.66/assign=0.68) were calibrated against the
  // tighter v2 gap and left that 0.625 candidate un-mergeable: it clears eps
  // but the TIGHTER absolute_max_pair_distance ceiling (the real bar for a
  // 2-point cluster, not eps) required sim>=0.64. Loosened below to use the
  // v3 headroom while keeping a comfortable margin over the new ~0.46 ceiling.
  // IMPORTANT: these explicit eps/threshold pins are read BEFORE the preset
  // table in _resolve_people_cluster_config (env var wins over preset
  // default), so PEOPLE_CLUSTER_PRESET alone does nothing unless the values
  // below are kept in sync with it. See README "Tuning how aggressively faces
  // get merged" for the full preset table.
  // Nudged one more notch looser 2026-07-31 after confirming the first retune
  // merged a real cross-day pair (0.625 sim) — user spotted a few more
  // faces that still weren't merging. MIN_AUTO_FACE_MERGE_SIMILARITY (0.60,
  // below) acts as a hard floor on PEOPLE_MATCH_THRESHOLD, so 0.60 is as low
  // as match can go without also raising that floor.
  { name: 'PEOPLE_CLUSTER_PRESET', value: 'loose' }
  { name: 'PEOPLE_CLUSTER_EPS', value: '0.42' }
  { name: 'PEOPLE_CLUSTER_ABSOLUTE_MAX_PAIR_DISTANCE', value: '0.40' }
  { name: 'PEOPLE_CLUSTER_MAX_PAIR_DISTANCE', value: '0.40' }
  { name: 'PEOPLE_MATCH_THRESHOLD', value: '0.60' }
  // Lowered 0.62 -> 0.58 (2026-11-13), the first calibration on the AdaFace
  // -mp tiers actually in use: faces within a week of each other, often the
  // same day, sat at 0.53-0.60 in separate people. Replayed over a 15,435-face
  // library together with PEOPLE_CLUSTER_ASSIGN_CERTAIN (app.py), people fell
  // ~5,500 -> ~2,200-2,650 while distinct faces of one photo put in one person
  // went 13-14 -> 19-23 of 12,539 pairs. 0.55 pushed that to 24-31.
  { name: 'PEOPLE_CLUSTER_ASSIGN_THRESHOLD', value: '0.58' }
  // Master safety floor that previously clamped EVERY auto path (match / assign /
  // propagate) up to 0.98 and blocked all automatic merges once v2 embeddings
  // landed. Lowered so the preset thresholds above actually govern. 0.58 lets
  // the assign threshold above reach 0.58; match (0.60) and propagation (0.74)
  // sit above it either way.
  { name: 'MIN_AUTO_FACE_MERGE_SIMILARITY', value: '0.58' }
  // Identity propagation: use a named person's rep embedding to pull their faces
  // out of unnamed clusters (auto-move above AUTO, review queue above REVIEW).
  // This — NOT PEOPLE_CLUSTER_EPS/PEOPLE_MATCH_THRESHOLD above — is the lever
  // for "named cluster absorbs an unnamed one": recluster deliberately excludes
  // named people's own faces from its clustering pool (protects named clusters
  // from being scattered), so a named person can only grow via "Find more
  // faces" (this threshold), never via a plain recluster. REVIEW lowered
  // 2026-07-31 (0.62->0.58) after measuring a real named/unnamed pair at 0.602
  // that should have surfaced as a review suggestion but didn't.
  { name: 'PEOPLE_PROPAGATE_AUTO_THRESHOLD', value: '0.74' }
  { name: 'PEOPLE_PROPAGATE_REVIEW_THRESHOLD', value: '0.58' }
  // Was 'false' 2026-08-22..2026-09-02: with this off, the browser's own EXIF
  // report made _apply_client_processing_results do a synchronous, blocking
  // reverse-geocode call (was Nominatim, up to GEOCODER_TIMEOUT=8s) inline in
  // /upload/client-processing -- the real explanation for that endpoint's
  // previously-observed 33-61s average latency. That justification is gone:
  // maps_utils.reverse_geocode is now an offline in-process K-D tree lookup
  // (no network call, ~microseconds, see maps_utils.py/gunicorn.conf.py),
  // not a rate-limited third-party HTTP request. Back to 'true' so upload
  // responses carry city/country immediately instead of waiting on the
  // ipworker queue. Still duplicate work, since the vision role
  // (ipworker always queues 'map_detection' too, via
  // _queue_ipwork_processing, deduped by the existing _step_locked_done race
  // guard) -- fine now that the duplicated work is ~microseconds instead of
  // an 8s HTTP call. gunicorn.conf.py's post_fork hook prewarms the K-D tree
  // on every worker (re)spawn so this doesn't reintroduce a stall after each
  // --max-requests recycle.
  { name: 'MAPS_ON_UPLOAD', value: 'true' }
  { name: 'MAPS_QUEUE_ON_UPLOAD', value: 'true' }
  // Minimum interval between automatic full-recluster (DBSCAN) maintenance
  // passes per user -- new faces are assigned synchronously in-process via
  // _assign_faces_to_people_incrementally (no worker involved) as they
  // arrive, so this pass only needs to run occasionally to merge fragmented
  // unnamed-person clusters. Without this gate, a sustained multi-hour
  // backfill kept re-firing it every ~2 minutes, keeping ownphotostore-worker
  // alive continuously doing a full re-cluster of the whole library.
  { name: 'PEOPLE_CLUSTER_MAINTENANCE_COOLDOWN_SECONDS', value: '1800' }
]

resource core 'Microsoft.App/containerApps@2025-01-01' = {
  name: coreAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      // Session affinity (stickySessions) is only valid in Single revision mode.
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 5000
        transport: 'auto'
        customDomains: customDomainConfig.core
        ipSecurityRestrictions: ingressIpRestrictions
        // Each client stays on one replica, so a replica only caches the search databases of its own clients.
        stickySessions: {
          affinity: 'sticky'
        }
        traffic: [
          { latestRevision: true, weight: 100 }
        ]
      }
      secrets: concat(originAuthSecrets, [
        { name: 'owner-password', value: ownerPasswordSecret }
        { name: 'session-secret', value: sessionSecret }
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      // A scale-down or a gunicorn recycle must let the core lane finish the chunk in hand (up to 30 s) and the
      // write-behind drain (up to 20 s) inside gunicorn's 60 s graceful timeout. The platform default is 30 s.
      terminationGracePeriodSeconds: 90
      revisionSuffix: deployRevisionTag
      containers: [
        {
          name: 'core'
          image: coreAppImage
          volumeMounts: [
            { volumeName: 'index-cache', mountPath: '/mnt/photostore/shared' }
            // Ephemeral (replica-local) disk for the SQLite search database -- SQLite needs a
            // real local filesystem, not the SMB share. Re-fetched from Blob per replica.
            { volumeName: 'search-db', mountPath: '/var/lib/photostore/search-db' }
          ]
          resources: {
            // 2026-09-03: raised from 1.25vCPU/2.5Gi live on photostore-test
            // after a sustained OOM crash-loop (working-set pinned at the
            // 2.5Gi ceiling for 3+ hours, 6 OOMKilled + dozens of
            // ContainerBackOff/ReplicaUnhealthy events, confirmed via
            // ContainerAppSystemLogs_CL) -- every request landing on a
            // mid-restart replica stalled, which is what made pagination and
            // RAW/CR3 preview generation both feel "incredibly slow". Matches
            // worker/ipworker's existing 2vCPU/4Gi tier.
            //
            // 2026-09-17: lowered to 0.5vCPU/1Gi now that upload (2026-09-16)
            // and people/library/public (2026-09-17, see the 'extras' app
            // below) have all moved off this role -- 'backend' now only
            // carries auth+photos+albums+system, the everyday browse/search/
            // delete/albums-CRUD loop, and the original OOM driver (upload's
            // finalize/init-batch/client-processing) lives on its own app
            // now. GUNICORN_THREADS dropped 4->2 to match (see below) --
            // residual risk is a burst of concurrent RAW/CR3 on-demand
            // preview decodes (still in photos_bp) pushing close to 1Gi;
            // watch WorkingSetBytes after this ships and raise if it
            // recurs near the ceiling the way the pre-split backend did.
            //
            // 2026-09-17 (same day): 0.5vCPU/1Gi/1-worker/2-thread was too
            // small for real traffic -- live access-batch/processing-status
            // calls were queueing past capacity and timing out into 502/503s
            // within minutes of this shipping (RunningAtMaxScale at 5
            // replicas, observed 30-115s response times). Raised to
            // 1vCPU/2Gi (Container Apps requires memory to scale with CPU in
            // lockstep -- 1.0 vCPU only pairs with 2Gi, not 1Gi).
            //
            // 2026-09-21: a same-day attempt to cut back to 0.5vCPU/1Gi
            // (with maxReplicas also cut 5->2) was drafted but never shipped
            // -- reverted after checking real forenkla-qa platform metrics
            // (Azure Monitor CpuPercentage, no Log Analytics workspace is
            // actually attached to any live env right now) showed CPU
            // already spiking to 89% on THIS 1.0vCPU tier during the one day
            // with real traffic. Cutting to 0.5vCPU would have reintroduced
            // the exact 502/503 incident above on data, not just risk.
            //
            // 2026-09-29: cut to 0.5vCPU/1Gi again on forenkla-ppe, this time
            // deliberately retried (not a blind repeat of the 2026-09-21
            // attempt above) because three fixes landed on this app's
            // remaining surface since that revert: 591adc4 (jobs table
            // split, fixes the unscoped partition scan behind
            // /api/jobs/status), 532304f (/api/photos/search-index no longer
            // blocks inline on a dirty lexical-index rebuild), and
            // 9075cfc/abfefb2 (/explore and /photos/timeline no longer block
            // on a cold full-library scan). Confirmed live and stable
            // (0 restarts) after real traffic including a 713-file upload
            // burst the same day. Residual risk, NOT covered by any of the
            // above: semantic/CLIP cosine-similarity scoring for
            // /photos/search still runs inline per-candidate on request
            // threads, and CR3/RAW on-demand preview decode is a known
            // memory-spike risk that's now much closer to this 1Gi ceiling
            // than the 2Gi budget it was originally sized against. Watch
            // WorkingSetBytes/p90 latency for OOM or 502/503 recurrence; if
            // it reappears, these two are the first places to look before
            // reverting to 1.0/2Gi.
            //
            // 2026-10-08: people_bp (person/face CRUD, merges) joined this
            // role, moved off 'extras' -- see that resource's comment for
            // why this was judged safe (get_person's request-path full-
            // account scan was replaced with a bounded per-person fetch;
            // merge's own full-account scan is accepted as low-frequency/
            // explicit, unlike a scroll/list endpoint). Not pre-emptively
            // bumped for this move -- watch real post-move WorkingSetBytes/
            // CpuPercentage (same methodology as every dated resize above)
            // and resize only if a measurement, not a guess, calls for it.
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'core' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreAppImage }
            // Shared Azure Files volume: index blobs are cached here by ETag so a
            // restart/scale-out re-reads from disk instead of re-downloading them.
            { name: 'INDEX_DISK_CACHE_DIR', value: '/mnt/photostore/shared/index-cache' }
            { name: 'SEARCH_DB_DIR', value: '/var/lib/photostore/search-db' }
            // Must fit the replica's ephemeral storage (0.5 vCPU -> ~2GiB); oldest files evicted.
            { name: 'SEARCH_DB_MAX_CACHE_MB', value: '1200' }
            { name: 'GALLERY_PAGES_FROM_DB', value: galleryPagesFromDb ? 'true' : 'false' }
            { name: 'SORT_INDEX_CLIENT_MAX_ROWS', value: string(sortIndexClientMaxRows) }
            // Gunicorn workers are separate processes and the app is imported
            // AFTER fork (no --preload), so every worker loads its own copy of
            // numpy/scipy/scikit-learn/Pillow + the Azure SDKs (~250-350 MB
            // each) and primes its own vector-index cache -- each additional
            // worker duplicates that baseline RSS, while threads share it.
            //
            // 2026-10-01: raised 1->2 to fix a live ContainerBackOff crash
            // loop on microsvcpoc-dev: with a single worker process, both of
            // its GUNICORN_THREADS=2 request threads could get tied up by a
            // slow access-batch call (Table Storage fallback for filenames
            // outside the listing index), leaving nothing to answer the
            // liveness probe -- "liveness probe failed: connection refused"
            // in system events, 6+ restarts/replica in 40min. A second
            // worker is a separate process with its own thread pool, so it
            // keeps answering health checks even while worker 1 is
            // saturated. NOTE: the ~250-350MB/worker RSS duplication this
            // guards against above is only affordable because live
            // microsvcpoc-dev-backend is actually running 2vCPU/4Gi right
            // now, NOT the 0.5vCPU/1Gi this file's cpu/memory lines below
            // still say (unreconciled bicep/live drift -- see that resource
            // block's own comment history). Don't deploy this file's
            // cpu/memory values live without reconciling that drift first,
            // or this doubles RSS on a container sized for half a worker.
            { name: 'GUNICORN_WORKERS', value: '2' }
            // 2026-08-28: tried raising 4->12 live on photostore-test to fix
            // slow /upload/finalize|init-batch|client-processing|processing-
            // claim calls (each 20-90s+, ~19-28 concurrent against a 20-slot
            // fleet ceiling of 1 worker x 4 threads x 5 replicas -- looked
            // like textbook thread starvation, and CPU was only 70-90%/
            // replica, not pegged, seemingly ruling out CPU as the limit).
            // A second real HAR taken ~10min after the bump proved this
            // wrong: /upload/processing/claim (genuinely I/O-wait-bound --
            // a lease check) got dramatically faster (p50 0.3s->0.2s, p90
            // 45s->0.4s), but finalize/init-batch/client-processing got
            // WORSE (p50 37-45s->60-67s, p90 85-94s->197-240s, with p90/max
            // suspiciously clustered right at 240s across all three --
            // signature of a request/gateway timeout being hit under
            // contention, not organic slowness). Conclusion: those 3
            // handlers do enough CPU-bound Python work that more threads
            // caused GIL contention to dominate instead of relieving an I/O
            // queue -- same oversubscription failure mode already hit once
            // on ipworker's IPWORKER_CONCURRENCY (see docs/ipworker-
            // architecture.md), this time on the web tier. Reverted live to
            // 4 the same session. Don't re-raise this without first finding
            // and fixing (or moving off-thread) whatever CPU-bound work
            // those 3 handlers do per call -- more threads alone made it
            // worse, not better. (That finding was about finalize/init-batch/
            // client-processing specifically, which now live on the `upload`
            // app -- irrelevant to backend's own remaining handlers.)
            //
            // 2026-09-17: lowered 4->2 alongside the 0.5vCPU/1Gi resize
            // above -- 4 CPU-bound-capable threads on half a vCPU just
            // increases GIL contention without adding real parallelism, and
            // fewer concurrent threads bounds peak per-replica memory too.
            // 2026-12-07: raised 2->6 after the 48-user API fleet still timed out
            // on page-load reads with the auth/read caches in place: those calls
            // are mostly storage waits, and 2 threads x 2 workers left each
            // replica idle on I/O while requests queued. Measured in fleet_pl2.
            { name: 'GUNICORN_THREADS', value: '6' }
            // entrypoint.sh's default (400, +/-50 jitter) recycles the sole
            // worker (GUNICORN_WORKERS=1, so no second worker covers the
            // gap -- see entrypoint.sh's own comment) far too often under a
            // sustained heavy upload: caught live via Log Analytics + system
            // events during the 50GB/5827-file benchmark run -- gunicorn was
            // autorestarting its worker every ~15-30s, each recycle showing
            // up as a "readiness probe failed: connection refused" system
            // event and a capacity-zero window for that replica. Memory has
            // held stable at 1.4-1.6GB (well under the 2.5Gi limit) across
            // hours of this same sustained load at the OLD 400-request
            // interval, so the heap-fragmentation risk this setting guards
            // against is not actually being hit anywhere near that
            // frequently -- raised to recycle roughly an order of magnitude
            // less often. Revisit (lower again, or add a second worker
            // despite the RSS-duplication cost above) if memory growth shows
            // up at this new interval.
            { name: 'GUNICORN_MAX_REQUESTS', value: '4000' }
            { name: 'GUNICORN_MAX_REQUESTS_JITTER', value: '400' }
            // Prime vector indexes lazily on demand; eager startup priming can
            // inflate idle RSS and duplicate index memory across workers.
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
            // 2026-09-21: public_bp (the /public/album/<token> share page)
            // moved to the 'extras' role on 2026-09-17, but albums_bp here
            // still builds the shared publicUrl -- without this, it defaulted
            // to this app's OWN host, which 404s since backend no longer
            // serves that route. See public-album-share-preview memory.
            { name: 'ARCHIVE_PUBLIC_BASE_URL', value: archivePublicUrl }
            // Lets the search-index/sort-index SAS-mint routes fire a
            // fire-and-forget rebuild on the indexer role when they observe a
            // dirty manifest -- replacing the in-process background rebuild
            // backend used to run (which loaded the whole index blob into this
            // 1Gi container's memory, the OOM driver fixed 2026-09-30). Backend
            // never builds/loads the blob itself now; it only mints the URL and
            // nudges indexer. See _trigger_tools_index_rebuild in backend/app.py.
            { name: 'INDEXER_INTERNAL_URL', value: 'https://${indexer.properties.configuration.ingress.fqdn}' }
          ])
          // Explicit liveness probe, replacing whatever Container Apps'
          // unconfigured default was (no probes block existed here before --
          // every env var and timing choice on this container was deliberate
          // except this one). Targets the gunicorn-master-owned health
          // sidecar (port 5001, see gunicorn.conf.py's on_starting) instead
          // of the app's own port 5000: a liveness check against 5000 shares
          // fate with GUNICORN_THREADS -- if both of backend's two request
          // threads are tied up (e.g. access-batch's Table Storage
          // fallback), the probe queues behind them too and times out, which
          // is exactly the live 2026-10-01 ContainerBackOff crash loop this
          // fixes. The sidecar has zero dependency on app.py/Flask/storage
          // clients, so it keeps answering even when every app thread is
          // saturated -- it only stops if the master process itself is
          // actually dead, which is the one case a restart is correct.
          // Deliberately NOT overriding readiness here: whether a replica
          // should receive NEW traffic right now is a different question
          // from whether it should be killed, and the default readiness
          // behavior correctly reflects real app-port capacity.
          probes: [
            {
              type: 'Liveness'
              httpGet: {
                path: '/'
                port: 5001
                scheme: 'HTTP'
              }
              initialDelaySeconds: 5
              periodSeconds: 10
              timeoutSeconds: 5
              failureThreshold: 3
            }
          ]
        }
      ]
      volumes: [
        { name: 'index-cache', storageType: 'AzureFile', storageName: 'faiss-checkpoints' }
        { name: 'search-db', storageType: 'EmptyDir' }
      ]
      scale: {
        cooldownPeriod: 300
        minReplicas: 0
        // Was 3. Raised to 5 after a real HAR capture showed the client-side
        // upload-parallelism fix (effectiveRtt cross-check, see
        // browserAiShared.ts) unlocked bursts of 16-20 concurrent files --
        // real throughput went up ~7x, but 3 replicas x 4 threads = 12
        // threads couldn't absorb that peak (replica count was even observed
        // dipping to 1 mid-burst), so per-request latency on
        // finalize/client-processing got worse even as overall wall-clock
        // time improved. Only raises the ceiling under load -- minReplicas
        // stays 0, idle scale-to-zero is unaffected.
        //
        // 2026-09-21: a same-day cut to 2 (alongside the 0.5vCPU/1Gi draft
        // above) was reverted before shipping, same reasoning as the
        // cpu/memory comment above.
        maxReplicas: 5
        rules: [
          {
            // Was 15, then 8 (2x GUNICORN_THREADS), then 4 (1x) -- see git
            // history for that upload-era reasoning (finalize/client-
            // processing/UPLOAD_DISPATCH_CONCURRENCY), all now moot here
            // since upload runs on its own app (2026-09-16). 2026-09-17:
            // lowered to 2 to stay 1x GUNICORN_THREADS (now 2, see above)
            // for backend's remaining everyday browse/search/delete/albums
            // traffic -- cheap 0.5vCPU/1Gi replicas scaling out sooner under
            // a light-but-bursty gallery load is the intended trade, not a
            // cost concern (minReplicas stays 0; this only affects the
            // ceiling under real concurrent load).
            //
            // 2026-10-05: raised 2 -> 4 to match one replica's real capacity
            // (GUNICORN_WORKERS=2 x GUNICORN_THREADS=2). At 2, an 8-call page
            // of parallel gallery requests scaled 1 -> 4 replicas; each new
            // replica needs ~25s to pull the image and then re-downloads the
            // library search database, and serves nothing meanwhile. Do not
            // go much higher: a 0.5vCPU replica cannot serve 20 at once.
            name: 'http-scaler'
            http: {
              metadata: {
                concurrentRequests: '4'
              }
            }
          }
          {
            // The core lane queue (see core_lane.py). Every producer is a core request, so core is awake when a
            // message is sent; this rule keeps a replica up for a job that outlasts the cooldown and adds
            // replicas for a backlog. Three messages per replica: a new replica needs about 25 s to start and
            // serves nothing meanwhile. 'all' counts messages being worked on, so a running job is not scaled in.
            name: 'core-lane-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-core-lane'
                queueLength: '3'
                queueLengthStrategy: 'all'
              }
              identity: 'system'
            }
          }
        ]
      }
    }
  }
  // storageName is a literal, so explicitly wait for the SMB registration.
  dependsOn: [
    workerCheckpointStorage
  ]
}

var indexMaintenanceScaleRules = [
          {
            name: 'index-maintenance-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-index-maintenance'
                queueLength: '1'
                // Claimed messages remain work until ACK, including long builds.
                queueLengthStrategy: 'all'
              }
              identity: 'system'
            }
          }
          {
            // Delayed wakeups (coalescing / dedup-idle wait / retry backoff --
            // see INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME) are never actively
            // held, only waiting out a schedule, so 'visibleonly' correctly
            // reports empty while they wait -- same fix shape as
            // clustering-deferred-queue (see docs/benchmarks/cluster-false-starts-20261030.md).
            name: 'index-maintenance-deferred-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-index-maintenance-deferred'
                queueLength: '1'
                queueLengthStrategy: 'visibleonly'
              }
              identity: 'system'
            }
          }

]

// 2026-09-15: first real service split (see backend-cpu-optimization-2026-09
// memory's coupling map -- tools/workbench action-history logging was the
// least-entangled route group, touching only its own table, no shared
// caches). Same image as core, differing only by APP_ROLE=indexer, which
// app.py reads to register just tools_bp instead of the other 9 blueprints
// (see app.py's blueprint-registration block). Runs the full backendEnv
// (needs the same storage/session config to boot -- only the route
// registration differs, not the module's own startup), sized much smaller
// since this traffic is low-volume, best-effort history logging, not the
// gallery/upload hot path.
resource indexer 'Microsoft.App/containerApps@2025-01-01' = {
  name: indexerAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 5000
        transport: 'auto'
        customDomains: customDomainConfig.indexer
        ipSecurityRestrictions: ingressIpRestrictions
        traffic: [
          { latestRevision: true, weight: 100 }
        ]
      }
      secrets: concat(originAuthSecrets, [
        { name: 'owner-password', value: ownerPasswordSecret }
        { name: 'session-secret', value: sessionSecret }
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      terminationGracePeriodSeconds: 180
      revisionSuffix: deployRevisionTag
      containers: concat([
        {
          name: 'indexer'
          image: coreImage
          volumeMounts: [
            { volumeName: 'index-cache', mountPath: '/mnt/photostore/shared' }
          ]
          // Keep API threads separate from the worker's memory/CPU budget.
          // Separate scaling avoids reserving the worker for API-only requests.
          resources: {
            cpu: dedicatedIndexWorker ? json('0.5') : json('2.0')
            memory: dedicatedIndexWorker ? '1Gi' : '4Gi'
          }
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'indexer' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            // Shared Azure Files volume: index blobs are cached here by ETag so a
            // restart/scale-out re-reads from disk instead of re-downloading them.
            { name: 'INDEX_DISK_CACHE_DIR', value: '/mnt/photostore/shared/index-cache' }
            { name: 'GUNICORN_WORKERS', value: '1' }
            { name: 'GUNICORN_THREADS', value: '4' }
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }
      ], dedicatedIndexWorker && !separateIndexWorker ? [
        {
          name: 'index-maintenance'
          image: coreImage
          resources: {
            cpu: json('1.5')
            memory: '3Gi'
          }
          volumeMounts: [
            { volumeName: 'index-cache', mountPath: '/mnt/photostore/shared' }
          ]
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'index-worker' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            { name: 'INDEX_DISK_CACHE_DIR', value: '/mnt/photostore/shared/index-cache' }
            { name: 'INDEX_BUILD_WORK_DIR', value: '/mnt/photostore/shared/index-build' }
            { name: 'SEARCH_DB_DIR', value: '/tmp/photostore-index-search' }
            { name: 'SEARCH_DB_MAX_CACHE_MB', value: '3500' }
            { name: 'SEARCH_DB_SQLITE_CACHE_KB', value: '4096' }
            { name: 'WAVE_INCREMENTAL_PUBLISH', value: waveIncrementalPublish ? 'true' : 'false' }
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }
      ] : [])
      volumes: [
        { name: 'index-cache', storageType: 'AzureFile', storageName: 'faiss-checkpoints' }
      ]
      scale: {
        // Lowered from 300s: idle-cooldown tail was ~50% of billed replica
        // time (see docs/benchmarks/cluster-false-starts-20261030.md);
        // background worker, no user-facing cold-start latency to protect.
        cooldownPeriod: 60
        minReplicas: 0
        // One publisher process during migration; API and queue work are
        // isolated containers, while work leases protect restart overlap.
        maxReplicas: dedicatedIndexWorker ? 1 : 2
        rules: concat([
          {
            name: 'http-scaler'
            http: {
              metadata: {
                concurrentRequests: '10'
              }
            }
          }
        ], dedicatedIndexWorker && !separateIndexWorker ? indexMaintenanceScaleRules : [])
      }
    }
  }
  // storageName is a literal, so explicitly wait for the SMB registration.
  dependsOn: [
    workerCheckpointStorage
  ]
}


// No ingress or HTTP scaler: Tools browsing cannot activate this allocation.
resource indexWorker 'Microsoft.App/containerApps@2025-01-01' = if (dedicatedIndexWorker && separateIndexWorker) {
  name: indexWorkerAppName
  location: location
  identity: { type: 'SystemAssigned' }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      secrets: concat(originAuthSecrets, [
        { name: 'owner-password', value: ownerPasswordSecret }
        { name: 'session-secret', value: sessionSecret }
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      revisionSuffix: deployRevisionTag
      terminationGracePeriodSeconds: 180
      containers: [
        {
          name: 'index-maintenance'
          image: coreImage
          resources: {
            cpu: json('1.5')
            memory: '3Gi'
          }
          volumeMounts: [
            { volumeName: 'index-cache', mountPath: '/mnt/photostore/shared' }
          ]
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'index-worker' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            { name: 'INDEX_DISK_CACHE_DIR', value: '/mnt/photostore/shared/index-cache' }
            { name: 'INDEX_BUILD_WORK_DIR', value: '/mnt/photostore/shared/index-build' }
            { name: 'SEARCH_DB_DIR', value: '/tmp/photostore-index-search' }
            { name: 'SEARCH_DB_MAX_CACHE_MB', value: '3500' }
            { name: 'SEARCH_DB_SQLITE_CACHE_KB', value: '4096' }
            { name: 'WAVE_INCREMENTAL_PUBLISH', value: waveIncrementalPublish ? 'true' : 'false' }
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }

      ]
      volumes: [
        { name: 'index-cache', storageType: 'AzureFile', storageName: 'faiss-checkpoints' }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
        // 60s -> 30s (1 TB run: 36-44 s idle tail after every cold start). Claimed messages still
        // count under the 'all' strategy, so an in-flight job is never scaled away.
        cooldownPeriod: 30
        pollingInterval: 30
        rules: indexMaintenanceScaleRules
      }
    }
  }
  dependsOn: [workerCheckpointStorage]
}

// 2026-09-16: third service split -- admin (Tools/Workbench recovery actions:
// recluster, dedupe/suppress/unblock faces, rebuild people/vector index,
// repair stale memberships, purge orphaned data, library-wide backfill,
// per-selection ipwork enqueue). Sized like tools, not backend/upload: every
// admin route now only ever enqueues to the clustering worker (see
// _enqueue_admin_repair_job) instead of running a full-account scan inline,
// so it no longer needs backend's larger footprint -- see
// backend-cpu-optimization-2026-09 memory. Isolating this onto its own app
// also keeps its mutate-everything endpoints off the gallery-facing
// replica's attack surface.
resource recovery 'Microsoft.App/containerApps@2025-01-01' = {
  name: recoveryAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 5000
        transport: 'auto'
        customDomains: customDomainConfig.recovery
        ipSecurityRestrictions: ingressIpRestrictions
        traffic: [
          { latestRevision: true, weight: 100 }
        ]
      }
      secrets: concat(originAuthSecrets, [
        { name: 'owner-password', value: ownerPasswordSecret }
        { name: 'session-secret', value: sessionSecret }
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      revisionSuffix: deployRevisionTag
      containers: [
        {
          name: 'recovery'
          image: coreImage
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'recovery' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            { name: 'GUNICORN_WORKERS', value: '1' }
            { name: 'GUNICORN_THREADS', value: '4' }
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }
      ]
      scale: {
        // Lowered from 300s: background worker, no user-facing cold-start
        // latency to protect (see docs/benchmarks/cluster-false-starts-20261030.md).
        cooldownPeriod: 60
        minReplicas: 0
        maxReplicas: 2
        rules: [
          {
            name: 'http-scaler'
            http: {
              metadata: {
                concurrentRequests: '10'
              }
            }
          }
        ]
      }
    }
  }
}

// 2026-09-17: third service split -- people (person/face CRUD, merges,
// clustering-adjacent reads), library (invites/switch/export/clean
// orchestration), and public (share-link album/photo/thumbnail/preview
// streaming) all move off the core 'backend' role together. None of the
// three is hot enough alone to justify its own bicep footprint, but
// bundled they're the bulk of what kept backend's OOM-driven 2vCPU/4Gi
// sizing (see that resource's own comments) even after the tools/upload/
// admin splits: People page's per-partition face/embedding-index scans and
// library export/clean orchestration are secondary features, not the
// every-day browse/search/delete/albums-CRUD loop backend now targets (see
// backend-cpu-optimization-2026-09 memory). Sized moderately above the
// tools/admin floor, not down at it -- unlike those two, public_bp serves
// unauthenticated share-link traffic that can spike unpredictably (a link
// going viral, or a crawler fetching a share preview), and people_bp still
// does real per-partition Table scans for the People page (already
// server-side paginated -- see people-page-server-side-pagination memory --
// but real work all the same, unlike tools' pure history logging).
//
// 2026-10-08: people_bp moved back to 'backend' (app.py's role-dispatch
// block). Its one request-path full-account scan (get_person's old call
// into _load_user_face_summary_by_id) was replaced with a bounded fetch
// scoped to each person's own faceIds (_load_face_rows_by_ids) -- the thing
// that made it unsafe to share backend's thin 0.5vCPU/1Gi tier. merge's own
// full-account scan (resolving personId ownership, which Table Storage
// can't index) is left as-is and accepted on backend: it's a low-frequency,
// explicit, user-initiated cost, not a scroll/list-shaped one like
// get_person's old path was. Four endpoints with zero callers in the live
// frontend (list_persons, list_faces, the suggestions pair) were deleted
// outright rather than carried along, since they were the only genuinely
// unbounded-by-design reads in this blueprint. 'archive' now carries only
// library/public.
// 2026-11-02: library management now runs on core. Archive retains whole-library
// deletion/export/cleanup and public traffic, plus temporary management routes
// for old frontend bundles. No sizing/scaling change accompanies the split.
resource archive 'Microsoft.App/containerApps@2025-01-01' = {
  name: archiveAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 5000
        transport: 'auto'
        customDomains: customDomainConfig.archive
        ipSecurityRestrictions: ingressIpRestrictions
        traffic: [
          { latestRevision: true, weight: 100 }
        ]
      }
      secrets: concat(originAuthSecrets, [
        { name: 'owner-password', value: ownerPasswordSecret }
        { name: 'session-secret', value: sessionSecret }
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      revisionSuffix: deployRevisionTag
      containers: [
        {
          name: 'archive'
          image: coreImage
          volumeMounts: [
            { volumeName: 'index-cache', mountPath: '/mnt/photostore/shared' }
          ]
          // 2026-09-21: halved from 1.0vCPU/2Gi based on real forenkla-qa
          // platform metrics (max 40% CPU / 13% memory over the one 3-day
          // window with real activity). The library_export executor.map()
          // OOM this app's biggest memory risk (people/library/public
          // bundled here) was already fixed at the code level -- see
          // library-export-threadpool-map-oom writeup -- so this isn't
          // reverting into a still-open landmine the way worker's would be.
          // Watch WorkingSetBytes/OOMKilled on a real library_export run;
          // raise back to 1.0/2Gi if it recurs.
          //
          // 2026-10-08: people_bp left this app (moved to 'backend', see the
          // comment above this resource). Not pre-emptively downsized here --
          // the 40%/13% figures above already predate people's departure and
          // were measured with it present, so this size has slack to spare,
          // not a gap to fill. Re-measure before cutting further.
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'archive' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            { name: 'INDEX_DISK_CACHE_DIR', value: '/mnt/photostore/shared/index-cache' }
            { name: 'GUNICORN_WORKERS', value: '1' }
            { name: 'GUNICORN_THREADS', value: '4' }
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }
      ]
      volumes: [
        { name: 'index-cache', storageType: 'AzureFile', storageName: 'faiss-checkpoints' }
      ]
      scale: {
        // Lowered from 300s: background worker, no user-facing cold-start
        // latency to protect (see docs/benchmarks/cluster-false-starts-20261030.md).
        cooldownPeriod: 60
        minReplicas: 0
        maxReplicas: 3
        rules: [
          {
            name: 'http-scaler'
            http: {
              metadata: {
                concurrentRequests: '8'
              }
            }
          }
        ]
      }
    }
  }
  // storageName is a literal, so explicitly wait for the SMB registration.
  dependsOn: [
    workerCheckpointStorage
  ]
}

// 2026-09-15: second service split -- upload (init/finalize/processing-lease/
// known-hashes/corrupted-uploads). Unlike tools, this IS the traffic pattern
// that originally justified the backend's own 2vCPU/4Gi + maxReplicas=5 +
// GUNICORN_THREADS=4 + concurrentRequests=4 tuning (see backend resource's
// comments above -- finalize/init-batch/client-processing/processing-claim
// were the slow/thread-starved handlers those settings were tuned against),
// so this app inherits that same profile rather than starting smaller.
// Right-sizing the CORE backend now that it no longer carries this load is a
// deliberate follow-up, not done here -- better done from real per-service
// metrics post-split than guessed upfront.
//
// 2026-09-29: that follow-up done on forenkla-ppe -- a 2-hour Azure Monitor
// window (including a real 713-file upload burst) showed this app only
// hitting 0.43vCPU (21%) and 341MB (8% of 4Gi) at peak. Cut to 0.75vCPU/1.5Gi
// (~2x headroom over the observed peak); a follow-up 15-minute watch at the
// new size confirmed 0 restarts and CPU/memory both well within the new
// ceiling. Unlike worker/backend, this app has no documented OOM/starvation
// incident history at a smaller size -- init-batch/finalize-batch are
// lightweight coordination calls (the actual image bytes go browser->Blob
// directly, never through this app), so this resize carries materially less
// risk than the sibling apps' below.
resource upload 'Microsoft.App/containerApps@2025-01-01' = {
  name: uploadAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 5000
        transport: 'auto'
        customDomains: customDomainConfig.upload
        ipSecurityRestrictions: ingressIpRestrictions
        traffic: [
          { latestRevision: true, weight: 100 }
        ]
      }
      secrets: concat(originAuthSecrets, [
        { name: 'owner-password', value: ownerPasswordSecret }
        { name: 'session-secret', value: sessionSecret }
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      revisionSuffix: deployRevisionTag
      containers: [
        {
          name: 'upload'
          image: coreImage
          resources: {
            // Right-sized 2026-10-19 from observed usage: sustained peaks
            // ~30-40% of the old 0.75 vCPU / 1.5Gi allocation, memory peak
            // 424MB (22% of 1.5Gi). The one 96% CPU spike seen (one-minute
            // SHA-256 hash of a large RAW file during dedup check) will
            // throttle slightly at 0.5 vCPU, but that only slows one hash
            // op by a few seconds -- not worth 50% more idle-replica cost.
            //
            // 2026-10-31: partially reverted (0.5->0.75 vCPU, 1Gi->1.5Gi) to
            // retest more per-replica capacity -- but via GUNICORN_WORKERS,
            // not GUNICORN_THREADS. Raising THREADS for these exact handlers
            // (finalize/init-batch/client-processing) was already tried live
            // (2026-08-28, 4->12) and made things WORSE: p90 latency 85-94s
            // -> 197-240s, clustered right at the gateway timeout -- because
            // those handlers do real CPU-bound work per call (the SHA-256
            // dedup hash above) that holds the GIL, so more threads in one
            // process just adds contention, not parallelism. WORKERS are
            // separate processes with their own GIL, so this is a genuinely
            // different lever, not a retry of the disproven one. The CPU/
            // memory bump pairs with it because a 2nd worker duplicates the
            // ~250-350MB numpy/Pillow/Azure-SDK import baseline (see
            // backend's own GUNICORN_WORKERS comment) and needs real spare
            // CPU to actually run concurrently with the first instead of
            // time-slicing the same 0.5 vCPU. Watch WorkingSetBytes/
            // UsageNanoCores after this ships; revert both the worker count
            // and this sizing together if it doesn't hold up live.
            cpu: json('0.75')
            memory: '1.5Gi'
          }
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'upload' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            // 2026-10-31: 1->2, see the resources comment above for why this
            // (not GUNICORN_THREADS) is the lever being retested.
            { name: 'GUNICORN_WORKERS', value: '2' }
            { name: 'GUNICORN_THREADS', value: '4' }
            { name: 'GUNICORN_MAX_REQUESTS', value: '4000' }
            { name: 'GUNICORN_MAX_REQUESTS_JITTER', value: '400' }
            { name: 'VECTOR_INDEX_PRIME_ON_STARTUP', value: 'false' }
            { name: 'OWNER_PASSWORD', secretRef: 'owner-password' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }
      ]
      scale: {
        // Reverted to 300s (was briefly lowered to 60s alongside the other
        // background-worker apps, see fe773f3) -- upload is user-facing
        // during active uploads, unlike cluster/indexer/recovery/archive.
        // Confirmed live on forenklaprep1-dev: a 60s cooldown let KEDA scale
        // 5->1 replicas during a lull mid-upload, then a resumed burst
        // pushed the lone survivor to 55-58% CPU for ~9 minutes and timed
        // out a client-side 15s admission call ("Upload admission failed:
        // The server took too long to respond"). 300s rides out that kind
        // of lull instead of scaling down into it.
        cooldownPeriod: 300
        minReplicas: 0
        maxReplicas: uploadMaxReplicas
        rules: [
          {
            name: 'http-scaler'
            http: {
              metadata: {
                // 2026-10-31: 4->8, matching GUNICORN_WORKERS=2 x
                // GUNICORN_THREADS=4 (see resources comment above) -- same
                // 1x-real-capacity convention this threshold has followed
                // historically (not 2x), so sustained demand still has to
                // clearly exceed one replica's real capacity to trigger
                // scale-out rather than sitting flush with it.
                // 2026-11-22: now the uploadConcurrentRequests parameter (live
                // QA value 32). A one-browser test never exceeded 4 requests in
                // flight, so neither 8 nor 32 has been exercised under load.
                concurrentRequests: string(uploadConcurrentRequests)
              }
            }
          }
        ]
      }
    }
  }
  dependsOn: [ uploadSessionsTable ]
}

resource web 'Microsoft.App/containerApps@2025-01-01' = {
  name: webAppName
  location: location
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      secrets: originAuthSecrets
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 80
        transport: 'auto'
        customDomains: customDomainConfig.web
        ipSecurityRestrictions: ingressIpRestrictions
        traffic: [
          { latestRevision: true, weight: 100 }
        ]
      }
    }
    template: {
      containers: [
        {
          name: 'web'
          image: webImage
          resources: {
            cpu: json('0.25')
            memory: '0.5Gi'
          }
          env: concat([
            { name: 'APP_CONFIG_API_BASE_URL', value: corePublicUrl }
            { name: 'APP_CONFIG_UPLOAD_BASE_URL', value: uploadPublicUrl }
            { name: 'APP_CONFIG_INDEXER_API_BASE_URL', value: indexerPublicUrl }
            { name: 'APP_CONFIG_RECOVERY_API_BASE_URL', value: recoveryPublicUrl }
            { name: 'APP_CONFIG_ARCHIVE_API_BASE_URL', value: archivePublicUrl }
            { name: 'APP_CONFIG_SPA_BASE_URL', value: webUrl }
            // Lets the web container's CSP allow only this storage account instead of *.blob.core.windows.net.
            { name: 'STORAGE_ACCOUNT_NAME', value: storageAccountName }
            { name: 'APP_CONFIG_AUTH_MODE', value: 'password' }
            { name: 'APP_CONFIG_UPLOAD_WAVE_EXECUTION_ENABLED', value: enableWaveExecution ? 'true' : 'false' }
            { name: 'APP_CONFIG_BROWSER_UPLOAD_PREPARATION', value: browserUploadPreparation ? 'true' : 'false' }
            { name: 'APP_CONFIG_FACE_API_MODEL_URL', value: '/models/face-api' }
            // Explicit pin, added with the AdaFace swap: docker-entrypoint.sh
            // generates window.__APP_CONFIG__.arcFaceModelUrl at container start
            // and falls back to the OLD arcface path if this isn't set. The
            // adaface1 deploy shipped without this pin, so the browser kept
            // loading the old ArcFace model via that fallback even after the
            // code/version-string change -- embeddingVersion got relabeled to
            // adaface1 but the actual embeddings computed were unchanged
            // (confirmed: identical cosine similarities to pre-swap values).
            { name: 'APP_CONFIG_ARC_FACE_MODEL_URL', value: '/models/browser-ai/models/adaface/model.onnx' }
          ], originAuthEnv)
        }
      ]
      scale: {
        // Lowered from 300s: idle-cooldown tail is pure waste here too.
        cooldownPeriod: 60
        // Scale-to-zero: nginx serving the SPA cold-starts in a couple of
        // seconds, and an idle deployment should cost nothing.
        minReplicas: 0
        maxReplicas: 2
      }
    }
  }
}

// The worker scales to ZERO and is woken by KEDA when the clustering queue has
// messages (2025-01-01 API for managed-identity scale rules; the queue itself
// is created by the backend at startup). An always-on worker polling an almost
// always-empty queue was the single largest fixed cost in the deployment.
resource cluster 'Microsoft.App/containerApps@2025-01-01' = {
  name: clusterAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      secrets: concat(originAuthSecrets, [
        { name: 'acs-connection-string', value: acsConnectionString }
      ])
    }
    template: {
      // 2026-09-16: run_clustering_worker's SIGTERM handler (see
      // clustering-worker-sigterm-job-loss writeup, 0ab311b) just sets a
      // threading.Event and lets the in-flight message finish -- unlike
      // ipworker's bounded drain-then-os._exit, it has no internal ceiling of
      // its own, so it depends entirely on this platform grace period being
      // long enough to cover the job. Confirmed live: a "Find more faces"
      // full-face-table propagate job outlived the ACA default of 30s,
      // KEDA scale-down SIGKILLed it mid-scan, and the orphaned jobs-table
      // row surfaced 15 minutes later as "Job did not finish (worker
      // restarted or timed out)" via /api/jobs/status's staleness sweep
      // (CLUSTERING_ACTIVE_JOB_STALE_MINUTES). Set below that 15-minute
      // cutoff so a job that's genuinely wedged still gets flagged failed
      // instead of the platform keeping a dead replica alive for the full
      // grace window.
      terminationGracePeriodSeconds: 600
      containers: [
        {
          name: 'cluster'
          image: coreImage
          // 2026-12-05: cut from 2 vCPU / 4Gi to 1 vCPU / 2Gi from the 1 TB run
          // (Azure Monitor, 5-min): CPU avg 0.48-0.55 of 2 vCPU, working set
          // peak 1.3 GiB, RSS peak 489 MB, library ~60k photos. Consumption
          // pairs memory 2 GiB per vCPU, so 1 vCPU is the smallest tier that
          // still fits the 1.3 GiB peak. Local ephemeral disk scales with CPU
          // (about 4 GiB at 1 vCPU, 8 GiB at 2), hence the lower
          // SEARCH_DB_MAX_CACHE_MB below. Rollback: restore 2.0 / 4Gi / 3500.
          resources: {
            cpu: json('1.0')
            memory: '2Gi'
          }
          volumeMounts: [
            { volumeName: 'faiss-work', mountPath: '/var/lib/photostore/faiss-work' }
            { volumeName: 'faiss-checkpoints', mountPath: '/mnt/photostore/faiss-checkpoints' }
          ]
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'cluster' }
            // The share-snapshot job writes the static page's archive API origin (full-resolution and download links).
            { name: 'ARCHIVE_PUBLIC_BASE_URL', value: archivePublicUrl }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: coreImage }
            { name: 'PEOPLE_FAISS_WORK_DIR', value: '/var/lib/photostore/faiss-work' }
            { name: 'PEOPLE_FAISS_CHECKPOINT_DIR', value: '/mnt/photostore/faiss-checkpoints' }
            // Same share the backend/tools mount at /mnt/photostore/shared -- worker builds the
            // vector/people-embedding indexes, so write-through here feeds every other role.
            { name: 'INDEX_DISK_CACHE_DIR', value: '/mnt/photostore/faiss-checkpoints/index-cache' }
            // Index builds stream rows/vectors into files on the Azure Files share (disk, not RAM);
            // SQLite scratch stays on local ephemeral disk (needs real file locking).
            { name: 'INDEX_BUILD_WORK_DIR', value: '/mnt/photostore/faiss-checkpoints/index-build' }
            { name: 'INDEX_BUILD_SQLITE_DIR', value: '/var/lib/photostore/faiss-work/index-build-sqlite' }
            // The worker's own copy of each library's search database (base + deltas) lives on local disk;
            // compaction snapshots it, so the budget must hold one library's database plus its copy.
            { name: 'SEARCH_DB_DIR', value: '/var/lib/photostore/faiss-work/search-db' }
            { name: 'SEARCH_DB_MAX_CACHE_MB', value: '2000' }
            { name: 'TMPDIR', value: '/var/lib/photostore/faiss-work' }
            { name: 'CLUSTERING_WORKER_POLL_SECONDS', value: '2' }
            // Opt-in microbatching (2026-10-02): adjacent same-library
            // incremental-assign messages share one Blob lease/revision
            // publication instead of paying that cost per message. Default
            // off upstream (CLUSTERING_WORKER_BATCH_SIZE=1); enabled here
            // after confirming correctness against the live backlog.
            { name: 'CLUSTERING_WORKER_BATCH_SIZE', value: '8' }
            // Short lease, actively renewed by run_clustering_worker every
            // CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS via update_message()
            // while a message is being processed -- NOT a fixed 1800s
            // upfront lease anymore. That used to be justified by "only one
            // consumer, no renewal needed", but live scale is actually
            // hundreds of replicas under KEDA queueLength-based autoscaling,
            // and a fixed long lease meant any scale-down that killed a
            // replica mid-job (confirmed live on a library_download export)
            // stranded its message, completely dead, for up to the rest of
            // that 1800s window. Short + renewed means a healthy worker's
            // message never actually expires no matter how long the job
            // runs, while a killed worker's message becomes reclaimable in
            // at most this many seconds.
            { name: 'CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS', value: '120' }
            { name: 'CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS', value: '40' }
            // Renewal above stops a *healthy* replica from ever losing its
            // message mid-job, but not a message that keeps getting
            // redelivered for other reasons (repeated restarts, a payload
            // that crashes the whole process before any exception handler
            // runs). Confirmed live 2026-09-03: duplicate clustering jobs
            // kept getting redelivered across unrelated restarts for hours.
            // Past this many dequeues, the message is dropped and its job
            // marked 'failed' instead of retried again.
            { name: 'CLUSTERING_WORKER_MAX_RETRIES', value: '5' }
            // library_clean/library_download run on their own queue (checked
            // by the worker before the general clustering queue -- see
            // run_clustering_worker) so a user-initiated destructive wipe or
            // export never sits FIFO behind auto-triggered clustering
            // backfill. _execute_library_clean/_execute_library_download are
            // idempotent/resumable, and most redeliveries on this queue come
            // from worker restarts/redeploys/KEDA scale-down SIGTERMs rather
            // than the job's own logic failing (see
            // clustering-worker-sigterm-job-loss writeup), so this ceiling is
            // deliberately much higher than CLUSTERING_WORKER_MAX_RETRIES --
            // still finite so a genuinely poisoned library eventually stops
            // instead of retrying forever.
            { name: 'LIBRARY_CLEAN_MAX_RETRIES', value: '30' }
            // The worker sends the "cleanup complete" email once a library_clean
            // job finishes; without this it silently no-ops (is_configured()
            // false) since ACS_CONNECTION_STRING lived only on the backend's env.
            { name: 'ACS_CONNECTION_STRING', secretRef: 'acs-connection-string' }
          ])
        }
      ]
      volumes: [
        { name: 'faiss-work', storageType: 'EmptyDir' }
        { name: 'faiss-checkpoints', storageType: 'AzureFile', storageName: 'faiss-checkpoints' }
      ]
      scale: {
        // Lowered from 300s: measured ~50% of billed replica-time was
        // idle-cooldown tail (docs/benchmarks/cluster-false-starts-20261030.md).
        // Background worker, no user-facing cold-start latency to protect.
        // 60s -> 30s (1 TB run): 160 wakes, median 180 s apart, each paid a ~52 s idle tail;
        // gaps under 60 s were rare so the tail was nearly all billed idle.
        cooldownPeriod: 30
        // Queued and claimed work keep this worker active. Once queues drain,
        // scale to zero; checkpoints support the next cold start.
        minReplicas: clusterMinReplicas
        maxReplicas: 1
        rules: [
          {
            name: 'clustering-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-clustering'
                queueLength: '1'
                // Renewing visibility must not hide active clustering from KEDA.
                queueLengthStrategy: 'all'
              }
              identity: 'system'
            }
          }
          {
            // Separate rule (not just a higher-priority poll order inside the
            // worker) so a library-ops backlog alone -- with the clustering
            // queue empty -- still scales the worker up from zero instead of
            // waiting for the next unrelated clustering trigger.
            name: 'library-ops-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-library-ops'
                queueLength: '1'
                // Includes claimed work and delayed release checks. Delayed
                // checks retain the worker until handled; hiding them would
                // also hide an actively running library operation.
                queueLengthStrategy: 'all'
              }
              identity: 'system'
            }
          }
          {
            // Deferred wave-continuation retries (progress/barrier_wait/
            // artifact_cleanup/wave_active -- see send_stage in
            // wave_runtime.py) land on this sibling queue instead of
            // photostore-clustering, specifically so they can use
            // 'visibleonly' here. The main clustering-queue rule above needs
            // 'all' to avoid SIGTERM-killing an actively-renewed in-flight
            // job, but that same setting can't distinguish a real in-flight
            // message from one that's invisible only because it's
            // deliberately scheduled for later -- every scheduled retry was
            // keeping that rule's queueLength>=1 for its whole delay,
            // measured live 2026-10-30 at ~45% of cluster wake-ups doing zero
            // work (docs/benchmarks/cluster-false-starts-20261030.md).
            name: 'clustering-deferred-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-clustering-deferred'
                queueLength: '1'
                queueLengthStrategy: 'visibleonly'
              }
              identity: 'system'
            }
          }
        ]
      }
    }
  }
  // storageName is a literal, so explicitly wait for the SMB registration.
  dependsOn: [
    workerCheckpointStorage
    uploadSessionsTable
  ]
}

// vision mirrors the browser's OCR/face/vision/geo pipeline server-side
// (see backend/ipwork_*.py) -- always deployed. Modeled directly on `cluster` above:
// scales to zero, woken by KEDA when its own queue has messages, its own
// image (NOT coreImage -- see visionImage's description for why).
resource vision 'Microsoft.App/containerApps@2025-01-01' = {
  name: visionAppName
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: managedEnvironment.id
    configuration: {
      secrets: concat(originAuthSecrets, [
        { name: 'session-secret', value: sessionSecret }
      ])
    }
    template: {
      containers: [
        {
          name: 'vision'
          image: visionImage
          // Same footprint as worker's 2vCPU/4Gi (see above): a single pass
          // runs YOLO face detection, MediaPipe landmarks, AdaFace embedding,
          // CLIP tagging, and tesseract OCR in sequence for one photo.
          resources: {
            cpu: json('2.0')
            memory: '4Gi'
          }
          volumeMounts: [
            { volumeName: 'index-cache', mountPath: '/mnt/photostore/shared' }
          ]
          env: concat(backendEnv, originAuthEnv, [
            { name: 'APP_ROLE', value: 'vision' }
            { name: 'UPLOAD_WAVE_DEPLOYMENT_ID', value: visionImage }
            { name: 'IPWORKER_POLL_SECONDS', value: '2' }
            // Shared Azure Files volume, same share indexer/worker/clustering
            // already mount: a crash (SIGKILL/OOM, not a graceful SIGTERM
            // drain) between buffering a face-identified filename and the
            // idle/manual flush sending it to clustering would otherwise lose
            // it silently, since _cluster_batch_buffers is in-memory only.
            // See _write_cluster_buffer_checkpoint / _recover_stranded_cluster_buffer_checkpoints.
            { name: 'CLUSTER_BUFFER_CHECKPOINT_DIR', value: '/mnt/photostore/shared/cluster-buffers' }
            // How many photos one replica processes concurrently (see
            // IPWORKER_CONCURRENCY in backend/app.py). History: raised live to 3
            // out-of-band (bicep/live drift 2026-08-25), then lowered to 2 on
            // 2026-08-27 when 3 concurrent OCR/face passes oversubscribed 2 vCPU
            // (per-message steps_ms ran 2-5x a single photo's own step-sum --
            // CPU oversubscription, not I/O wait). That oversubscription was
            // then fixed at its source by the native-thread caps below
            // (OMP_THREAD_LIMIT=1, OPENBLAS_NUM_THREADS=1). A matched Azure run
            // (docs/benchmarks/vision-concurrency-azure-20261029.md) showed 3
            // workers beat 2 by ~15-24% while apply/storage still has wait to
            // overlap, and 3 has run live since. 3 is now the source of truth
            // (was still '2' in bicep -- drift corrected 2026-10-30). Retest and
            // consider returning to 2 if apply/persistence gets much faster
            // under the same 2 vCPU quota.
            // Raised to 5 on 2026-11-26 after matched Azure waves on 2 vCPU /
            // 4 GiB (about 10k photos each): 3 -> ~7.3k photos/h, 4 -> ~8.7k,
            // 5 -> ~9.2k, and 5 reproduced at 211 photos per attempt-minute on
            // both 2 and 4 vCPU. 4 vCPU with 10/16/20 workers gave no more
            // (the single vision process is the ceiling) and 16+ was slower
            // from CLIP lock queueing, so 5 is the setting for 2 vCPU / 4 GiB.
            { name: 'IPWORKER_CONCURRENCY', value: '5' }
            // Confirmed live 2026-08-27: this image's tesseract build spawns
            // multiple OS threads per image_to_string() call by default (no
            // prior thread cap existed anywhere in this Dockerfile/entrypoint).
            // At IPWORKER_CONCURRENCY=2 on 2 vCPU that's a second, previously
            // invisible layer of the exact same CPU-oversubscription bug the
            // concurrency lowering above already fixed once -- two OCR calls
            // each internally multi-threaded were still fighting over 2 real
            // cores. Capping tesseract to 1 thread per call measured a
            // one-sample OCR drop from 5474ms to 2439ms and a live aggregate
            // throughput gain of 2052/hr -> 2724/hr (+33%) via the same
            // thumbnail_status='done' done-delta method used to validate the
            // concurrency fix. No correctness impact -- purely how many OS
            // threads one call spawns, not what it returns.
            { name: 'OMP_THREAD_LIMIT', value: string(visionModelThreads) }
            // Separate from Tesseract's OpenMP cap: NumPy/SciPy/OpenCV use
            // OpenBLAS pools. Matched two-CPU runs measured 29.5% less stage
            // wall time at one BLAS thread, with identical outputs on 48 inputs.
            // Keep aligned with the Vision image default; this single-thread cap
            // is what makes IPWORKER_CONCURRENCY=3 safe on 2 vCPU.
            { name: 'OPENBLAS_NUM_THREADS', value: string(visionModelThreads) }
            // Model intra-op threads (backend/model_threads.py): 1 unless a live test says otherwise.
            { name: 'IPWORK_MODEL_THREADS', value: string(visionModelThreads) }
            // Run the per-image CLIP image/text encode through a one-thread FP32
            // ONNX session instead of PyTorch (backend/vision_utils.py). Same
            // weights, preprocessing, normalization and shared model lock; a
            // matched local run (docs/benchmarks/vision-next-gains-independent-
            // 20261029.md) measured ~7% less wall AND CPU per encode at identical
            // embeddings (cosine > 0.999999). Fixed batch size 1 (a dynamic axis
            // regressed the single-image case). Exports the towers once at warmup
            // and falls back to PyTorch if export/load fails, so it can degrade
            // but never break encoding. Enabled live 2026-10-30 (was an az
            // env-var override before this; bicep is now the source of truth).
            { name: 'IPWORK_CLIP_ONNX', value: 'true' }
            // receive_messages() with no visibility_timeout defaults to Azure's
            // 30s, which a single ipwork pass (YOLO + MediaPipe + AdaFace + CLIP
            // + tesseract OCR in sequence) can exceed -- see
            // IPWORKER_VISIBILITY_TIMEOUT_SECONDS in backend/app.py for why this
            // matches IPWORKER_LEASE_SECONDS. Unlike the clustering worker (which
            // now actively renews its lease via update_message() -- see
            // CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS above -- so its base
            // timeout can be short regardless of job length), ipworker has no
            // renewal, so this value has to be a fixed upper bound on how long
            // one message's processing can legitimately take.
            { name: 'IPWORKER_VISIBILITY_TIMEOUT_SECONDS', value: '300' }
            // Distinct from IPWORK_LEASE_RETRY_LIMIT below (which only bounds
            // the lease_busy race) -- this bounds *every* outcome. A message
            // whose processing reliably crashes the whole replica (a
            // corrupt/poison image) never reaches _process_ipwork_message's
            // own except block, so without this it would be redelivered by
            // Azure forever. See CLUSTERING_WORKER_MAX_RETRIES above -- same
            // production incident (2026-09-03) motivated both.
            { name: 'IPWORKER_MAX_RETRIES', value: '5' }
            // Default (20s, see backend/app.py) is tuned for interactive
            // backend requests. A single ipwork pass takes ~60-90s, so at the
            // default TTL the per-photo people/face partition scan
            // (_load_people_embedding_index, _load_user_face_summary_by_id)
            // is cold again before the next photo -- every photo re-scans
            // the full people/face tables instead of reusing the cache.
            // Backend/worker keep the 20s default; only ipworker's per-photo
            // cadence outlasts it.
            { name: 'PEOPLE_SCAN_CACHE_TTL_SECONDS', value: '120' }
            // Maintenance may run only while queue-triggered work has this
            // replica active. Never add a periodic scale-up trigger.
            { name: 'IPWORK_SWEEP_INTERVAL_SECONDS', value: '432000' }
            // Lets vision trigger a derived-index rebuild on the indexer
            // role (2vCPU/4Gi) when it drains the queue -- and every
            // IPWORKER_INDEX_REBUILD_MILESTONE files on a very large import --
            // via a direct service-to-service POST authenticated with a session
            // token it mints itself (SESSION_SECRET is shared across all
            // roles). See _trigger_tools_index_rebuild in backend/app.py.
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
            { name: 'INDEXER_INTERNAL_URL', value: 'https://${indexer.properties.configuration.ingress.fqdn}' }
          ])
        }
      ]
      volumes: [
        { name: 'index-cache', storageType: 'AzureFile', storageName: 'faiss-checkpoints' }
      ]
      scale: {
        // Shorter than the 300s barrier retry so idle retries can scale to zero.
        cooldownPeriod: 60
        minReplicas: 0
        // 1: uploads release their vision work in one burst at upload end
        // (IPWORK_DEFER_UNTIL_UPLOAD_END), and a measured 1809-file run used
        // ~0.5s of pure processing per photo at ~8% CPU, so one replica
        // (IPWORKER_CONCURRENCY=2) drains a burst without the extra replicas.
        // Raise it if library backfills drain too slowly.
        maxReplicas: 1
        rules: [
          {
            name: 'ipwork-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-ipwork'
                // Each wave message can keep a replica's source pool busy.
                // Request one replica per message so independent libraries
                // can scale out without waiting for a third queued wave.
                queueLength: '1'
                // A wave message can own hundreds of images. It remains
                // invisible while its receipt is renewed, so count it until
                // ACK; otherwise KEDA scales down during healthy processing.
                // Delayed tag maintenance uses the visible-only sibling queue.
                queueLengthStrategy: 'all'
              }
              identity: 'system'
            }
          }
          {
            name: 'ipwork-deferred-queue'
            custom: {
              type: 'azure-queue'
              metadata: {
                accountName: storageAccountName
                queueName: 'photostore-ipwork-deferred'
                queueLength: '1'
                queueLengthStrategy: 'visibleonly'
              }
              identity: 'system'
            }
          }
        ]
      }
    }
  }
}

// Grant the core and cluster managed identities data-plane access to storage.
resource coreStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, core.id, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: core.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource clusterStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, cluster.id, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: cluster.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

// The worker switches the storage static website on itself (a data-plane setting ARM cannot express), which
// needs account-level rights beyond the data roles above.
resource clusterStaticWebsiteRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (enableShareSnapshot) {
  name: guid(storage.id, cluster.id, '17d1049b-9a84-46fb-8f53-869881c3d3ab')
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '17d1049b-9a84-46fb-8f53-869881c3d3ab') // Storage Account Contributor
    principalId: cluster.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource visionStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, visionAppName, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: vision.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource indexerStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, indexer.id, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: indexer.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource indexWorkerStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: if (dedicatedIndexWorker && separateIndexWorker) {
    name: guid(storage.id, indexWorkerAppName, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: indexWorker!.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource uploadStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, upload.id, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: upload.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource recoveryStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, recovery.id, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: recovery.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource archiveStorageRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for roleId in storageRoleIds: {
    name: guid(storage.id, archive.id, roleId)
    scope: storage
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleId)
      principalId: archive.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

// Core negotiates subscriptions without waking indexer. Retain indexer's grant
// for publishing and negotiation by older browser bundles; cluster and vision (tag
// index) also publish.
resource indexPushRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for appRole in ['indexer', 'cluster', 'core', 'index-worker', 'vision']: if (enableIndexPush && (appRole != 'index-worker' || (dedicatedIndexWorker && separateIndexWorker))) {
  name: guid(indexPush!.id, appRole, 'index-events-owner')
  scope: indexPush
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '12cf5a90-567b-43ae-8102-96cf46c7d9b4')
    principalId: appRole == 'index-worker' ? indexWorker!.identity.principalId : appRole == 'indexer' ? indexer.identity.principalId : appRole == 'core' ? core.identity.principalId : appRole == 'vision' ? vision.identity.principalId : cluster.identity.principalId
    principalType: 'ServicePrincipal'
  }
}]

@description('Open this URL in your browser to use Photostore.')
output appUrl string = webUrl

@description('Address to give users: the always-on front door on the static website when share snapshots are enabled (shows the app at once while it wakes), otherwise the web app itself.')
output homeUrl string = enableShareSnapshot ? storage.properties.primaryEndpoints.web : webUrl

@description('Core API URL.')
output apiUrl string = corePublicUrl

@description('Indexer (workbench action-history + derived-index builder) API URL.')
output indexerUrl string = indexerPublicUrl

@description('Upload API URL.')
output uploadUrl string = uploadPublicUrl

@description('Recovery (Tools/Workbench recovery actions) API URL.')
output recoveryUrl string = recoveryPublicUrl

@description('Archive (people/library/public) API URL.')
output archiveUrl string = archivePublicUrl


// There is no standing wave-recovery compute host: no scheduled sweep, no
// persistent job resource. Recovery rides on real wave-lifecycle events
// (routes/upload_wave_shadow.py's opportunistic nudge) and explicit manual
// repair; a library with no activity and nobody visiting self-heals only
// when one of those happens again. Fresh-install certificate bootstrap and
// same-protocol upgrade migration each provision a throwaway Manual-trigger
// job of their own at deploy time (see deploy/fresh_wave.py, deploy/
// upgrade_wave.py) instead of reusing a pre-declared standing resource.

@description('TXT value for the asuid.<host> DNS records that prove domain ownership when adding custom domains.')
output customDomainVerificationId string = managedEnvironment.properties.customDomainConfiguration.customDomainVerificationId

@description('DNS records (domain, SPF, DKIM, DKIM2) to add for the custom email domain. Empty without emailCustomDomain.')
output emailDnsRecords object = emailCustomDomainEnabled ? any(emailCustomDomainResource.properties.verificationRecords) : {}

@description('Name of the Azure Communication Services email service, for the domain verification calls.')
output emailServiceName string = emailService.name
