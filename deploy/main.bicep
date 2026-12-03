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

@description('Where OCR/face/vision/geo processing runs. "browser": entirely client-side -- no extra cost, works everywhere. "backend" (default): the browser skips this work entirely and a new vision container processes every upload server-side instead -- better for low-power/mobile clients, and enables bulk background reprocessing of an existing library, at the cost of running vision (which needs meaningfully more CPU/memory than the rest of this deployment). "both": the browser and vision both attempt it and whichever finishes first for a given photo wins -- doubles compute cost per step, useful mainly for comparing the two paths.')
@allowed([
  'browser'
  'backend'
  'both'
])
param processingMode string = 'backend'

@description('Public core API image. Defaults to an immutable @sha256 digest (rewritten by the publish workflow after each qualified release), never :latest, so installs never auto-upgrade. To upgrade an EXISTING deployment, override with the new release digest.')
param coreImage string = 'ghcr.io/git4rajat/photostore-backend@sha256:846dc0775302895b8daf7638cd5f30a99bb7b3261c412f0ed68c9d7695c3666d'

@description('Public web (frontend) image. Defaults to an immutable @sha256 digest, never :latest, same as coreImage above.')
param webImage string = 'ghcr.io/git4rajat/photostore-frontend@sha256:d3227c91155e9d894f2c24499d80dc432583271e5a1c342e68ff899ca1202c72'

@description('Public vision (server-side image processing) image. Only pulled/deployed when processingMode is "backend" or "both". Same digest-pinning guidance as coreImage applies.')
param visionImage string = 'ghcr.io/git4rajat/photostore-ipworker@sha256:4132ab3b0f91ead5d5a8ffaab7899ebd7998934430d54727d06d30836e5b4c70'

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

@description('Upload app: maximum replicas. Live QA value after the 2026-11-22 portal change.')
@minValue(1)
@maxValue(30)
param uploadMaxReplicas int = 2

@description('Vision: intra-op threads per model call (IPWORK_MODEL_THREADS), also the OMP/OpenBLAS thread caps. Keep 1: measured 2026-11-26 at 2 vCPU with IPWORKER_CONCURRENCY=5, 2 threads cost about 22% of files per hour and 40% more CPU per file, because the cores are already about 84% busy across the concurrent source threads. Raise only together with more vCPU, after a live test.')
@minValue(1)
@maxValue(16)
param visionModelThreads int = 1

@description('Enable qualified wave execution after certificate seeding; fresh installs use deploy/fresh_wave.py.')
param enableWaveExecution bool = true
@description('Enroll newly created empty libraries only. Existing libraries never change ownership.')
param enableNewWaveLibraries bool = true
@description('Exact-image capability ID. Fresh wave activation requires the seeded release certificate; never leave empty.')
param waveCapabilityId string = 'bcb43b6095b69678fd753feb0b635ba177200a11a7404f387df2e208887a443e'
@description('Earlier release certificates this release may replace in place (set by the release pin job).')
param waveCompatibleCapabilities string = 'c81efbac48fa60db316509e750033ac0fda0a5cac47040c990d879e316636f79,a85e66f2d8414938f981fe929a6ff12521eb9f9f70cee937a097f3e300da04ed,8e74d205a0077bb724a269cb3adbf5bf24134ba40a08fddc238010f91ce7fed7,4ae7540ca717859ce48dfd682d8810aecef9ce2bdaa2731ee83b7c5b26702867,068c935a6f1e896d0afab944a2fddfbb4a0d4a5bc948200a2c3995f3bc72b32b,b1116947eb60991a9c1015cadd850d97fff746aaddf9edfd782028313848891d,c91b9d9229ac155b5becf0f190da72c27bba5508681c02616614b08040a8377e,862e75c88a42c531ef347fb09da4d8e16bdf534255c356318d155e3538c7bf7d'
@description('Source commit of the pinned release (set by the release pin job).')
param waveSourceCommit string = 'a3a36aca7381b1058f25ef97740bb8abd1272eff'
param waveBootstrapPending bool = false
param semanticTextEmbeddingEnabled bool = false
@description('Serve gallery pages from each library database (tile rows) instead of one table read per photo. Off by default; settled photos only, and a photo changed on the serving replica in the last 10 minutes is read live. Libraries built before this release must rebuild their database first.')
param galleryPagesFromDb bool = false

@description('Provision managed WebSocket notifications when library indexes are published.')
param enableIndexPush bool = true

@description('Custom domain (e.g. example.com). Empty keeps the Azure-provided addresses. When set, the apps are served at app., api., upload., indexer., recovery. and archive. under it.')
param customDomain string = ''
@description('Custom-domain deployment phase. false: add the hostnames unbound and create the free managed certificates (the DNS records must already exist). true: bind the certificates. Deploy once with false, then again with true.')
param customDomainBind bool = false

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
    processingMode: upgradeExisting ? any(existing!.outputs.processingMode) : processingMode
    coreImage: coreImage
    webImage: webImage
    visionImage: visionImage
    clusterFileShareQuotaGiB: clusterFileShareQuotaGiB
    clusterMinReplicas: clusterMinReplicas
    dedicatedIndexWorker: dedicatedIndexWorker
    separateIndexWorker: separateIndexWorker
    enableIndexPush: enableIndexPush
    uploadConcurrentRequests: uploadConcurrentRequests
    visionModelThreads: visionModelThreads
    uploadMaxReplicas: uploadMaxReplicas
    enableWaveExecution: enableWaveExecution
    enableNewWaveLibraries: enableNewWaveLibraries
    waveCapabilityId: waveCapabilityId
    waveCompatibleCapabilities: waveCompatibleCapabilities
    waveSourceCommit: waveSourceCommit
    waveBootstrapPending: waveBootstrapPending
    semanticTextEmbeddingEnabled: semanticTextEmbeddingEnabled
    galleryPagesFromDb: galleryPagesFromDb
    logAnalyticsWorkspaceName: logAnalyticsWorkspaceName
    enableLogAnalytics: enableLogAnalytics
    enableShareSnapshot: enableShareSnapshot
    customDomain: customDomain
    customDomainBind: customDomainBind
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
