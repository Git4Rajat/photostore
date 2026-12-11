// Photostore — one-click deployment entry point (subscription scoped).
//
// This template runs at SUBSCRIPTION scope so it can create the resource group
// itself. The portal "Deploy to Azure" button therefore only asks for a
// subscription + region (and a name) — it never makes the user pick or create
// a resource group first. All actual resources live in resources.bicep, which
// is deployed into the group created here.
//
// Pulls PUBLIC prebuilt container images from ghcr.io — no build step required.
// Authentication is OFF by default, so the app runs immediately.

targetScope = 'subscription'

@description('Base name used as a prefix for resources. Lowercase letters and numbers work best.')
@minLength(3)
@maxLength(17)
param appName string = 'photostore'

@description('Name of the resource group to create for all Photostore resources.')
param resourceGroupName string = '${appName}-rg'

@description('Azure region for the resource group and all resources.')
param location string = deployment().location

@description('Upgrade an existing deployment in place; login email, email data location and processing mode are taken from it.')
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

@description('Public core API image. Defaults to an immutable @sha256 digest (rewritten by the publish workflow after each qualified release), never :latest, so installs never auto-upgrade. To upgrade an EXISTING deployment, override with the new release digest.')
param coreImage string = 'ghcr.io/git4rajat/photostore-backend@sha256:9c68e00389f946faf27931f00550133f0b7f9679e9f80944868397945b813146'

@description('Optional separate image for the core role alone (photostore-core: no ffmpeg, ExifTool, faiss or scikit-learn, so it pulls and boots faster). Empty means core shares coreImage like every other backend role. Pinned to an immutable @sha256 digest by the publish workflow.')
param coreRoleImage string = 'ghcr.io/git4rajat/photostore-core@sha256:e7da0a009db4a0cd07b893545f2c5ba80399f04637bfbab36b8d624b716b4e64'

@description('Public web (frontend) image. Defaults to an immutable @sha256 digest, never :latest, same as coreImage above.')
param webImage string = 'ghcr.io/git4rajat/photostore-frontend@sha256:aaff8f4858d20c306021916c5897648f3948d9ae9c44cbe7a35b21b84f4590b6'

@description('Public vision (server-side image processing) image. Same digest-pinning guidance as coreImage applies.')
param visionImage string = 'ghcr.io/git4rajat/photostore-ipworker@sha256:01e124cbc494d95b4f51d3bfc6e1b3b84c8fad58d96dba57ba9aea0a3b00aea0'

@description('Quota in GiB for the dedicated clustering FAISS checkpoint SMB share. Local SQLite/work files remain on ephemeral storage.')
@minValue(1)
@maxValue(5120)
param clusterFileShareQuotaGiB int = 100

@description('Clustering replica floor. Must remain zero; queued and in-flight work keep the worker active. Checkpoints support recovery after idle scale-down.')
@minValue(0)
@maxValue(0)
param clusterMinReplicas int = 0

@description('Required: use a dedicated index-maintenance consumer. Cluster publishing is no longer supported.')
@allowed([true])
param dedicatedIndexWorker bool = true

@description('Run maintenance in its own queue-scaled app instead of the Tools API sidecar.')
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
param waveCapabilityId string = 'fba186c70acefd27b10dc6fc3c734cf1a73ff2d321cc7644bedae051fb984386'
@description('Earlier release certificates this release may replace in place (set by the release pin job).')
param waveCompatibleCapabilities string = 'e0521fde8577a8c149754955004f6e22cc60adeb32414a581ecbebc2d551c935,b61d1e1d0054d9713e04c5791ae1646973bef0f01fc4ddb7b476e8ec8b0b4a66,91667b560711ecdd301cbad80767fdc0d1ed5322bb1a808339df383b8b1e6580,53f37475f4b656b3589f77262f1ec9c723902f7e6f7311ebeae73feefc571a49,65b89576a7365357056e946e39c46824bd0856a7a94af3305f1aaf40bf715ccc,e88aae04f407c53f51d517d63045956b7e3eb344be3964c552de3e60ed22cbfc,c9a75bd51ffdcb9b8bb50e37ae6642ec66f8e763db2e8520ce6681ff519b8ae1,ea736fb931b079c4beb7a9247cf85b02a724a5b28bf022d52affc7069fc1ff7b'
@description('Source commit of the pinned release (set by the release pin job).')
param waveSourceCommit string = '41a489cc29e5abc7d5f89e2b99694255bdfb2397'
param waveBootstrapPending bool = false
param semanticTextEmbeddingEnabled bool = false
@description('Serve gallery pages from each library database (tile rows) instead of one table read per photo. On by default; settled photos only, and a photo changed on the serving replica in the last 10 minutes is read live. Libraries built before this release must rebuild their database first.')
param galleryPagesFromDb bool = true

@description('Skip the startup table/queue/container "create if not exists" calls on boots of an image that already ran them (recorded in the config table per image). Turn off to run them on every boot, for example after deleting a table by hand.')
param startupProvisioningMarker bool = true

@description('Libraries with more photos than this are paged from the server instead of downloading the whole-library sort index first (about 190 B per photo compressed, which a slow connection waits for before the first photo shows). Applies to the core role. 0 turns it off, which keeps the download for every library below the built-in 200,000-row limit.')
param sortIndexClientMaxRows int = 10000

@description('Provision managed WebSocket notifications when library indexes are published.')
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

@description('Name of an existing Log Analytics workspace (in this resource group) to send Container Apps console/system logs to. Leave blank (the one-click-deploy default) for no log destination. Required on every redeploy of an EXISTING environment that already has this wired up -- the managedEnvironment resource replaces its properties wholesale, so omitting this on a redeploy silently disconnects logging even if it was set up out-of-band or by a previous deploy.')
param logAnalyticsWorkspaceName string = ''

@description('Create a Log Analytics workspace and send Container Apps logs to it (off by default). Ignored when logAnalyticsWorkspaceName names an existing workspace.')
param enableLogAnalytics bool = false

@description('Serve shared albums from a static snapshot on the storage account first (instant first paint while the app wakes). The worker switches the storage static website on by itself the first time a share is created; turn this off to skip that and use the web app URL directly.')
param enableShareSnapshot bool = true

@description('Optional public origin for shared-album links, e.g. https://s.example.com (Cloudflare Worker in deploy/cloudflare-worker-share, see its README). Empty keeps links on the storage static-website address.')
param shareSnapshotPublicUrl string = ''

// Create the resource group that will hold everything.
resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: location
}

// Upgrade mode: read what the existing deployment already has instead of asking again.
module existing 'existing.bicep' = if (upgradeExisting) {
  name: 'photostore-existing'
  scope: rg
  params: {
    appName: appName
  }
}

// Deploy all Photostore resources into the group above.
module app 'resources.bicep' = {
  name: 'photostore-resources'
  scope: rg
  params: {
    appName: appName
    location: location
    upgradeExisting: upgradeExisting
    adminEmail: upgradeExisting ? existing!.outputs.ownerEmail : adminEmail
    adminPassword: adminPassword
    emailDataLocation: upgradeExisting ? any(existing!.outputs.emailDataLocation) : emailDataLocation
    coreImage: coreImage
    coreRoleImage: coreRoleImage
    webImage: webImage
    visionImage: visionImage
    clusterFileShareQuotaGiB: clusterFileShareQuotaGiB
    clusterMinReplicas: clusterMinReplicas
    dedicatedIndexWorker: dedicatedIndexWorker
    separateIndexWorker: separateIndexWorker
    enableIndexPush: enableIndexPush
    waveIncrementalPublish: waveIncrementalPublish
    uploadConcurrentRequests: uploadConcurrentRequests
    waveClusterLiveFacePrefetchEnabled: waveClusterLiveFacePrefetchEnabled
    waveClusterEmbeddingPrefetchEnabled: waveClusterEmbeddingPrefetchEnabled
    waveClusterBaselineShadowEnabled: waveClusterBaselineShadowEnabled
    waveClusterBaselineCarryForwardEnabled: waveClusterBaselineCarryForwardEnabled
    writeBehindEnabled: writeBehindEnabled
    writeBehindCoalesceMaxNames: writeBehindCoalesceMaxNames
    queuedJobStaleMinutes: queuedJobStaleMinutes
    libraryClaimLeaseSeconds: libraryClaimLeaseSeconds
    coreLaneEnabled: coreLaneEnabled
    waveCoalesceHoldSeconds: waveCoalesceHoldSeconds
    waveCoalesceMaxFiles: waveCoalesceMaxFiles
    waveCoalesceMaxSeconds: waveCoalesceMaxSeconds
    uploadMetadataInlineEnabled: uploadMetadataInlineEnabled
    directDerivativeUploadEnabled: directDerivativeUploadEnabled
    waveClusterPageApplyEnabled: waveClusterPageApplyEnabled
    peopleFaissColdReadaheadEnabled: peopleFaissColdReadaheadEnabled
    visionModelThreads: visionModelThreads
    libraryRevisionUnownedFaceWritesExempt: libraryRevisionUnownedFaceWritesExempt
    inviteeLibraryActive: inviteeLibraryActive
    uploadMaxReplicas: uploadMaxReplicas
    enableWaveExecution: enableWaveExecution
    enableNewWaveLibraries: enableNewWaveLibraries
    waveCapabilityId: waveCapabilityId
    waveCompatibleCapabilities: waveCompatibleCapabilities
    waveSourceCommit: waveSourceCommit
    waveBootstrapPending: waveBootstrapPending
    semanticTextEmbeddingEnabled: semanticTextEmbeddingEnabled
    galleryPagesFromDb: galleryPagesFromDb
    startupProvisioningMarker: startupProvisioningMarker
    sortIndexClientMaxRows: sortIndexClientMaxRows
    logAnalyticsWorkspaceName: logAnalyticsWorkspaceName
    enableLogAnalytics: enableLogAnalytics
    enableShareSnapshot: enableShareSnapshot
    shareSnapshotPublicUrl: shareSnapshotPublicUrl
    customDomain: customDomain
    customDomainBind: customDomainBind
    emailCustomDomain: emailCustomDomain
    emailCustomDomainLink: emailCustomDomainLink
    restrictToCloudflare: restrictToCloudflare
    originAuthSecret: originAuthSecret
  }
}

@description('URL of the deployed Photostore web app.')
output appUrl string = app.outputs.appUrl

@description('Address to give users: the static front door when share snapshots are enabled, otherwise the web app URL.')
output homeUrl string = app.outputs.homeUrl

@description('URL of the core API.')
output apiUrl string = app.outputs.apiUrl

@description('URL of the indexer (workbench action-history + derived-index builder) API.')
output indexerUrl string = app.outputs.indexerUrl

@description('URL of the upload API.')
output uploadUrl string = app.outputs.uploadUrl

@description('URL of the recovery (Tools/Workbench recovery actions) API.')
output recoveryUrl string = app.outputs.recoveryUrl

@description('URL of the archive (people/library/public) API.')
output archiveUrl string = app.outputs.archiveUrl

@description('TXT value for the asuid.<host> DNS records that prove domain ownership when adding custom domains.')
output customDomainVerificationId string = app.outputs.customDomainVerificationId

@description('DNS records (domain, SPF, DKIM, DKIM2) to add for the custom email domain. Empty without emailCustomDomain.')
output emailDnsRecords object = app.outputs.emailDnsRecords

@description('Name of the Azure Communication Services email service, for the domain verification calls.')
output emailServiceName string = app.outputs.emailServiceName
