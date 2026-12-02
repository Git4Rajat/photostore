import { hasForegroundDemand, onForegroundReturn } from '../services/foregroundDemand';
import { sessionScope } from '../services/sessionScope';
import { FINALIZE_BATCH_MAX_SIZE, finalizeBatchWindow } from '../services/finalizeBatchPolicy';
import { UploadBlockSizer, blockBytesForFile } from '../services/uploadBlockSize';
import { UploadLaneController } from '../services/uploadLaneController';
import { acknowledgeStaleUpload, reconcileUploadSessions } from '../services/uploadSessionRecovery';
import { activityNotifications, fetchActivity, fetchProcessingSummary, loadAnnouncedActivity, processingSummaryText, resendInvite as postInviteResend, saveAnnouncedActivity } from '../services/activityNotifications';
import { observeExpiredWaveSession } from '../services/uploadWaveSync';
import { waveLiveEnabled, waveShadowEnabled } from '../services/uploadWaveClient';
import { bindWaveChild, declareWaveSelection, retryWaveOperation, pruneStaleWaveOperations, sameWaveLineage, waveParentFor } from '../services/uploadWaveOperations';
import { hasPendingEdits } from '../services/pendingEdits';
import { startIndexReadyPush } from '../services/indexReadyPush';
import { reportIndexBuilding } from '../services/indexBuilding';
import { preloadLocalIndexes } from '../services/preloadLocalIndexes';
import { startMediaTokenAutoRefresh } from '../services/mediaToken';
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { get, getUpload, postTools, postUpload, resolveApiUrl } from '../services/apiClient';
import { addJustUploaded } from '../services/justUploaded';
import { heartbeatWaveSession, quiesceWaveShadowSession, discardWaveShadowSession, stopWaveShadowSession, registerWaveItemsBatch, waveIdentityFor, ensureOpened as ensureWaveShadowSessionAdmitted, finalizeWaveShadowSession, resolveWaveShadowFile, reportFailedWaveFile, acknowledgeWaveFinalizedFile, cancelQueuedWaveSelection } from '../services/uploadWaveSync';
import { fileHashTimeoutMs, hashLargeFile, LARGE_FILE_HASH_THRESHOLD, withFileHashTimeout } from '../utils/largeFileHash';
import { getAccessToken, isAuthEnabled } from '../services/authClient';
import { isSessionExpiryRedirecting } from '../services/sessionExpiry';
import { getRuntimeConfig } from '../config/appConfig';
import { confirmDialog } from './shared/dialogs';
import type {
    AppNotification,
    BrowserAiLoadStage,
    BrowserAiModelState as SharedBrowserAiModelState,
    UploadProgress,
    UploadProfile,
    UploadStory,
    PersistedUploadFile,
    PersistedUploadSession,
} from '../types/browserProcessing';
import {
    CLIENT_PROCESSING_SCHEMA_VERSION,
    DEFAULT_UPLOAD_PROFILE,
    MAX_BACKEND_UPLOAD_CHUNK_BYTES,
    MAX_FINALIZE_RETRIES,
    MB,
    MAX_UPLOAD_RETRY_ATTEMPTS,
    PHOTO_CACHE_STORAGE_KEY,
    UPLOAD_SESSION_STORAGE_KEY,
    UPLOAD_STOPPED_ERROR,
    claimUploadRetryAttempt,
    clearUploadRetryAttempts,
    readUploadRetryAttemptCount,
    browserAiIdleState,
    browserAiLoadingState,
    browserAiUnsupportedState,
    formatBrowserAiReason,
    formatBytes,
    getAdaptiveUploadProfile,
    getBrowserAiUnsupportedReason,
    isBrowserAiNetworkRetryReason,
    isConstrainedUploadDevice,
    isUploadStoppedError,
} from './browserAiShared';
import { uploadPickerAccept, getFileExtension, isUploadableFilename, isVideoFilename, requiresBackendPreview, shouldSkipConvertedRawPreview } from '../utils/photoDisplay';
import { plural } from '../utils/format';
import { setProcessingPushLive, signalProcessing } from '../services/processingProgress';
import { shouldSuppressLeaseWarning } from '../utils/processingLease';
import { BackgroundKeepAlive } from '../services/backgroundKeepAlive';
import { getUnattendedConcurrencyBonus, reportBrowserProcessingOutcome } from '../services/unattendedProcessingScaler';
import { showToast } from '../services/toast';
import { setNotificationSink } from '../services/notificationSink';
import {
    loadNotificationHistory,
    saveNotificationHistory,
    pruneNotificationHistory,
    mergeNotificationHistory,
    MAX_NOTIFICATION_HISTORY,
} from '../services/notificationHistory';
import { publishLibraryChange } from '../services/libraryChanges';
import { checkKnownUploadHashes, fetchKnownUploadHashes, requestUploadHashRefresh, type UploadEndReason } from '../services/uploadKnownHashes';
import { perf } from '../services/perf';
import { UploadSessionStore } from '../services/uploadSessionStore';
import { uploadPreparationLimits } from '../services/uploadPreparationLimits';
import { UploadPreparationPipeline, blobHostGate, BLOB_PRIORITY_SMALL, preparedThumbnail, type PreparedUpload, type UploadAssetTargets } from '../services/uploadPreparationPipeline';
import type { UploadMetadataDescriptor } from '../utils/uploadMetadata';
import { prewarmBrowserExifTool } from '../utils/browserExifTool';
import {
    isFileSystemAccessSupported,
    isFileSystemFileHandle,
    pickUploadFilesViaFileSystemAccess,
    resolveFileFromHandle,
    type FileSystemFileHandle,
} from '../services/fileSystemAccess';
import {
    fetchJobStatuses,
    jobNotificationKey,
    indexNotificationGroup,
    isLikelyAuthenticated,
    loadSeenJobIds,
    persistSeenJobIds,
    onJobPollRequested,
    requestJobPoll,
    clusteringActivityLabel,
    ipworkActivityLabel,
    JOB_NOTIFY_WINDOW_MS,
    TERMINAL_JOB_STATUSES,
    TOASTABLE_JOB_KINDS,
    CLUSTERING_JOB_KINDS,
    type JobStatusRecord,
} from '../services/jobNotifications';

// While a background job is in flight the notifier polls this often; once no
// jobs are active it stops until a trigger site nudges it or the tab refocuses.
const JOB_POLL_INTERVAL_MS = 6000;
// Safety cap so a job that never reports a terminal status can't poll forever.
const JOB_POLL_MAX_MS = 20 * 60 * 1000;
// Shared-album opens and ending invites: one cheap Core read per visit, no more often than this.
const ACTIVITY_CHECK_INTERVAL_MS = 5 * 60 * 1000;
// A finished upload asks how processing went this often, and gives up after this long.
// Fallback cadence for a watched upload's summary: slower than it used to be, since the
// index push (see startIndexReadyPush) normally says when a wave finished. With the socket
// up only a rare safety read remains, in case the advisory was dropped or over budget.
const PROCESSING_POLL_MS = 2 * 60_000;
const PROCESSING_PUSH_SAFETY_POLL_MS = 10 * 60_000;
const PROCESSING_WATCH_MS = 3 * 60 * 60 * 1000;
// Clustering-kind completions (people_cluster after every upload, find-faces
// propagation after every merge) can finish many at once — a big upload fires
// one background job per photo, and a bulk "approve all suggestions" fires one
// per item. Both the bell and the toast batch these into a single entry.
// Originally flushed as soon as a poll observed no clustering job still
// queued/running, on the assumption a batch's jobs overlap in time (a fast
// upload burst does). That assumption breaks for a *slow* trickle — e.g. an
// embedding-version migration re-processing the whole library one photo every
// ~20-30s, each on its own non-overlapping clustering job — where "nothing in
// flight right now" is true between every single completion, producing one
// toast per photo instead of one for the whole sweep. Flushing is now debounced
// on a real quiet period (see scheduleClusterFlush/CLUSTER_FLUSH_QUIET_MS)
// instead: each new completion pushes the flush back out, so it only fires
// once the whole batch — fast burst or slow trickle alike — has genuinely
// gone quiet.
const CLUSTER_FLUSH_QUIET_MS = 40000;

// Same "steady trickle shouldn't look like starting/stopping" reasoning as
// CLUSTER_FLUSH_QUIET_MS: ipwork runs one job row per photo, so a 'both'-mode
// or 'backend'-mode batch has real gaps between individual job completions.
// Debounce the "finished" transition on the standalone server-processing
// notification (see ipworkProcessingNotificationIdRef) by this long before
// declaring it done, so it doesn't flap started/finished/started across a
// single upload's worth of per-photo jobs.
const IPWORK_PROCESSING_FINALIZE_QUIET_MS = 40000;

// A freshly-opened tab can fail the browser AI model load once even though
// nothing is actually broken -- WASM/manifest fetches racing the rest of page
// load, a momentary network blip. Retry a couple of times behind a visible
// "retrying" message rather than surfacing "unavailable" after one bad attempt.
const BROWSER_AI_LOAD_MAX_RETRIES = 2;
const browserAiLoadRetryDelayMs = (attempt: number) => Math.min(1500 * attempt, 4000);

type BrowserProcessingRuntime = typeof import('./browserProcessingRuntime');
type BlockBlobClientCtor = typeof import('@azure/storage-blob')['BlockBlobClient'];

let browserProcessingRuntimePromise: Promise<typeof import('./browserProcessingRuntime')> | null = null;
let blockBlobClientCtorPromise: Promise<BlockBlobClientCtor> | null = null;

// After a deploy the content-hashed chunks of the previous build are gone, so a page
// opened before it fails to import them ("Failed to fetch dynamically imported
// module: <url>"). Say what actually happened instead of surfacing the raw URL, and
// drop the cached rejection so a later attempt (after a refresh) is not poisoned.
const STALE_BUILD_MESSAGE = 'The app was updated while this page was open. Refresh the page and try again.';
const isStaleChunkError = (error: unknown) => /dynamically imported module|Importing a module script failed|error loading dynamically imported module/i
    .test(String((error as Error)?.message || error || ''));
const toStaleBuildError = (error: unknown) => (isStaleChunkError(error) ? new Error(STALE_BUILD_MESSAGE) : error);

const loadBrowserProcessingRuntime = () => {
    if (!browserProcessingRuntimePromise) {
        browserProcessingRuntimePromise = import('./browserProcessingRuntime').catch((error) => {
            browserProcessingRuntimePromise = null;
            throw toStaleBuildError(error);
        });
    }
    return browserProcessingRuntimePromise;
};

const loadBlockBlobClient = () => {
    if (!blockBlobClientCtorPromise) {
        blockBlobClientCtorPromise = import('@azure/storage-blob').then((module) => module.BlockBlobClient).catch((error) => {
            blockBlobClientCtorPromise = null;
            throw toStaleBuildError(error);
        });
    }
    return blockBlobClientCtorPromise;
};

const withBrowserProcessingRuntime = async <T,>(select: (runtime: BrowserProcessingRuntime) => Promise<T> | T): Promise<T> => (
    select(await loadBrowserProcessingRuntime())
);

const dataUrlToBlob = (dataUrl: string) => withBrowserProcessingRuntime((runtime) => runtime.dataUrlToBlob(dataUrl));
const idbDelete = (key: string) => withBrowserProcessingRuntime((runtime) => runtime.idbDelete(key));
// Mobile browsers give an origin a small, shared quota (iOS Safari especially),
// so on constrained devices never claim more than half of what is left --
// blobs that don't fit just skip resume caching instead of failing writes.
const getResumeCacheBudgetBytes = async (): Promise<number> => {
    if (!isConstrainedUploadDevice()) return Infinity;
    try {
        const { quota, usage } = await navigator.storage.estimate();
        if (quota) return Math.min(CONSTRAINED_DEVICE_CACHE_BUDGET_BYTES, Math.max(0, (quota - (usage || 0)) / 2));
    } catch {
        // Estimate unsupported -- fall back to the fixed budget.
    }
    return CONSTRAINED_DEVICE_CACHE_BUDGET_BYTES;
};
const idbSweepOrphans = (keep: (key: string) => boolean) => withBrowserProcessingRuntime((runtime) => runtime.idbSweepOrphans(keep));
const idbGet = (key: string) => withBrowserProcessingRuntime((runtime) => runtime.idbGet(key));
const idbPut = (key: string, value: Blob | File | FileSystemFileHandle) => withBrowserProcessingRuntime((runtime) => runtime.idbPut(key, value));
const readBlobArrayBuffer = (blob: Blob | File) => withBrowserProcessingRuntime((runtime) => runtime.readBlobArrayBuffer(blob));
const runBrowserProcessing = (...args: Parameters<BrowserProcessingRuntime['runBrowserProcessing']>) => (
    withBrowserProcessingRuntime((runtime) => runtime.runBrowserProcessing(...args))
);
const sha256ArrayBuffer = (buffer: ArrayBuffer) => withBrowserProcessingRuntime((runtime) => runtime.sha256ArrayBuffer(buffer));
const acquireBrowserAiModel = (onProgress?: (stage: BrowserAiLoadStage) => void) => withBrowserProcessingRuntime(
    (runtime) => runtime.acquireBrowserAiModel(onProgress) as Promise<SharedBrowserAiModelState>,
);
const createBrowserThumbnail = (source: Blob | File, rotationDegrees?: number) => (
    withBrowserProcessingRuntime((runtime) => runtime.createBrowserThumbnail(source, rotationDegrees))
);
const preloadNativeFaceModels = () => withBrowserProcessingRuntime((runtime) => runtime.preloadNativeFaceModels());
const createPersistentBrowserAiWorker = () => withBrowserProcessingRuntime((runtime) => runtime.createPersistentBrowserAiWorker());
type BrowserAiWorkerHandle = ReturnType<BrowserProcessingRuntime['createPersistentBrowserAiWorker']>;

const fetchProcessingBlob = async (url: string): Promise<Blob> => {
    const resolvedUrl = resolveApiUrl(url);
    const headers: Record<string, string> = {};
    const shouldAttachAuth = !/^https?:\/\//i.test(url);
    if (shouldAttachAuth) {
        const passwordToken = typeof window !== 'undefined'
            ? window.localStorage.getItem('photostore.passwordAuthToken') || ''
            : '';
        if (passwordToken) {
            headers.Authorization = `Bearer ${passwordToken}`;
        } else if (isAuthEnabled()) {
            const token = await getAccessToken();
            if (token) {
                headers.Authorization = `Bearer ${token}`;
            }
        }
    }
    const response = await fetch(resolvedUrl, {
        headers,
        credentials: /^https?:\/\//i.test(resolvedUrl) ? 'omit' : 'include',
    });
    if (!response.ok) {
        throw new Error(`Failed to fetch processing image: ${response.status}`);
    }
    return response.blob();
};

// RAW/HEIC files have no reliable orientation in their own embedded preview (the browser-side
// byte-scan fallback in resolveBrowserVisionSource/extractEmbeddedJpegPreview finds the same
// embedded JPEG a RAW container carries but can't correct its orientation the way the backend's
// extract_raw_preview_bytes does), so always prefer this backend-converted preview for them.
// Falls back to undefined (letting the caller fall through to the client-side extraction) on any
// failure -- this must not block thumbnail generation just because the preview endpoint hiccuped.
const fetchConvertedRawPreview = async (filename: string): Promise<Blob | undefined> => {
    if (!requiresBackendPreview(filename)) {
        return undefined;
    }
    try {
        const previewAccess = await get(`/api/photos/access/preview/${encodeURIComponent(filename)}`);
        const previewUrl = String(previewAccess?.url || '');
        if (!previewUrl) {
            return undefined;
        }
        const previewBlob = await fetchProcessingBlob(previewUrl);
        if (/^image\/jpe?g$/i.test(previewBlob.type || '') || previewBlob.size > 0) {
            return previewBlob;
        }
        return undefined;
    } catch (previewErr) {
        console.warn(`Converted JPEG preview was not available for ${filename}; falling back to embedded RAW preview.`, previewErr);
        return undefined;
    }
};

// Whether we can currently produce an Authorization header. When auth is
// enabled (password or entra mode) but the user has not logged in yet, there is
// no token, so automatic background calls like the browser-processing scheduler
// must not fire — otherwise they hit the backend and get a 401 before login.
const canAuthenticateRequests = async (): Promise<boolean> => {
    if (!isAuthEnabled()) {
        return true;
    }
    if (typeof window !== 'undefined'
        && window.localStorage.getItem('photostore.passwordAuthToken')) {
        return true;
    }
    return Boolean(await getAccessToken());
};

interface PendingUploadSummary {
    fileCount: number;
    failedCount: number;
}

interface BrowserProcessingNotificationState {
    id: string;
    totalCount: number;
    processedCount: number;
    failedCount: number;
    // Items that turned out to need no work this pass (e.g. already fully
    // processed/duplicate by the time this batch ran). Counted as "done" for
    // display purposes since totalCount already includes them but the normal
    // processedCount/failedCount increments never fire for them.
    skippedCount: number;
}

interface AppServicesContextValue {
    notifications: AppNotification[];
    unreadCount: number;
    addNotification: (title: string, details: string, progress?: UploadProgress) => string;
    updateNotification: (id: string, updates: Partial<AppNotification>) => void;
    clearNotifications: () => void;
    markAllNotificationsRead: () => void;
    /** Sends the invite behind an "Invite … ends tomorrow" notification again. */
    resendInvite: (notificationId: string) => Promise<void>;
    browserAiModelState: SharedBrowserAiModelState;
    browserAiLoadProgress: BrowserAiLoadStage | null;
    browserAiButtonDisabled: boolean;
    browserAiButtonLabel: string;
    browserAiButtonClass: string;
    loadBrowserAiModel: () => Promise<SharedBrowserAiModelState>;
    uploading: boolean;
    /** A Retry is checking cached files or reopening the upload; further clicks are ignored. */
    retryingUpload: boolean;
    uploadActive: boolean;
    uploadProgress: UploadProgress | null;
    /** Set while the selection is hashed to find files already in the library, before any bytes go up. */
    uploadCheckProgress: { checked: number; total: number } | null;
    pendingUploadSummary: PendingUploadSummary | null;
    pendingUploadFailedFiles: PersistedUploadFile[];
    queuedUploadFileCount: number;
    requestUpload: () => void;
    // Directly upload a set of files (e.g. drag-and-drop), bypassing the native
    // picker that requestUpload opens.
    startUpload: (filesToUpload: File[], handlesToUpload?: Map<File, FileSystemFileHandle>) => Promise<void>;
    resumeAllPendingUploads: () => Promise<void>;
    stopActiveUpload: () => void;
    // Pause: let files already uploading finish and form their wave, start none, keep the rest for Resume.
    pauseActiveUpload: () => void;
    pausingUpload: boolean;
    // Cancel: drop every file that never started; files that failed stay for Try again.
    cancelRemainingUpload: () => Promise<void>;
    // `scope`: 'resume' continues the files not yet tried, 'failed' retries only the ones that failed.
    // Left out, it resumes when anything is waiting, otherwise retries the failed ones.
    retryPersistedUploadSession: (sessionId?: string, scope?: 'resume' | 'failed') => Promise<void>;
    discardPersistedUploadSession: () => Promise<void>;
    registerUploadCompletionHandler: (handler: () => void | Promise<void>) => () => void;
    /** Called (debounced) when server-side work finished that changes what the library shows: photo
     *  processing, index builds, people grouping. Pages re-read their indexes/lists. */
    registerDataRefreshHandler: (handler: () => void | Promise<void>) => () => void;
    registerUploadErrorHandler: (handler: (message: string | null) => void) => () => void;
    releaseKnownHashesForFilenames: (filenames: string[]) => void;
    startBrowserProcessing: (options?: BrowserProcessingStartOptions) => Promise<number>;
    browserProcessingActive: boolean;
    // In-flight background jobs observed while Tools is open. Cleared on leaving
    // Tools so other views do not retain stale activity indicators.
    activeJobs: JobStatusRecord[];
    registerToolsPageJobPolling: () => () => void;
    clusteringActive: boolean;
    clusteringStatusLabel: string;
    ipworkActive: boolean;
    ipworkStatusLabel: string;
    libraryIndexReady: boolean | null;
}

export type BrowserProcessingAction = 'preview' | 'thumbnails' | 'exif' | 'ocr' | 'vision' | 'map' | 'faces';

interface BrowserProcessingStartOptions {
    actions?: BrowserProcessingAction[];
    filenames?: string[];
    items?: Array<{
        filename: string;
        rotation?: number;
    }>;
    force?: boolean;
}

const AppServicesContext = createContext<AppServicesContextValue | null>(null);

export const useAppServices = () => {
    const context = useContext(AppServicesContext);
    if (!context) {
        throw new Error('useAppServices must be used inside AppServicesProvider.');
    }
    return context;
};

// Init rejected the file's type (see _validate_media_filename): permanent,
// unlike the transient failures auto-retry exists for.
const isUnsupportedFileTypeError = (err: unknown): boolean => {
    const failure = err as { code?: unknown; response?: { data?: { code?: unknown } } } | null | undefined;
    return failure?.code === 'unsupported_file_type' || failure?.response?.data?.code === 'unsupported_file_type';
};

// A 401 means the session token is dead, so the server can never confirm this
// upload's closure for this browser; waiting on it would block new uploads forever.
const isSessionRejectedError = (err: unknown): boolean => {
    const failure = err as { status?: unknown; response?: { status?: unknown }; message?: unknown } | null | undefined;
    return failure?.status === 401 || failure?.response?.status === 401
        || (typeof failure?.message === 'string' && /invalid or expired session/i.test(failure.message));
};

const getUploadErrorMessage = (err: unknown, fallback: string): string => {
    if (typeof err === 'string') {
        return err;
    }
    if (err instanceof Error && err.message) {
        return err.message;
    }
    const responseMessage = (err as any)?.response?.data?.error || (err as any)?.response?.data?.message;
    if (typeof responseMessage === 'string' && responseMessage.trim()) {
        return responseMessage;
    }
    const message = (err as any)?.message;
    return typeof message === 'string' && message.trim() ? message : fallback;
};

// Matched against discardPersistedUploadSession's errors to detect the one
// specific backend Conflict raised by abandon() in backend/wave_settlement.py
// (`raise Conflict('A finalization is still in flight; retry abandonment
// later')`) -- a temporary, self-clearing wait (the finalize lease from a
// recent retry attempt hasn't expired yet), not a real failure. There's no
// shared error-code convention between this frontend and that backend
// Conflict (it's a bare RuntimeError with no `code` field), so this free-text
// match is the only mechanism available; if that backend message is ever
// reworded, update this regex to match.
const FINALIZATION_STILL_IN_FLIGHT_PATTERN = /finalization is still in flight/i;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

const waitForUploadRetry = (delay: number, signal: AbortSignal): Promise<void> => new Promise((resolve,reject) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const cleanup=() => {
        clearTimeout(timer);
        window.removeEventListener('online',online);
        signal.removeEventListener('abort',abort);
    };
    const abort=() => { cleanup(); reject(new Error(UPLOAD_STOPPED_ERROR)); };
    const online=() => {
        window.removeEventListener('online',online);
        timer=setTimeout(() => { cleanup(); resolve(); },delay);
    };
    if (signal.aborted) { abort(); return; }
    signal.addEventListener('abort',abort,{once:true});
    if (navigator.onLine) online();
    else window.addEventListener('online',online,{once:true});
});

// Caps how many submitted jobs run at once (at most `concurrency`), and lets
// a caller check slot availability BEFORE committing to run something -- see
// uploadDispatchGateRef (shared by finalize/client-processing/processing-
// claim) and uploadInitGateRef (init-batch's own, separate instance). `run`
// always eventually runs its job (queueing if busy); `onNextFreeSlot`
// registers a callback that fires once, the next time a slot frees up (used
// to defer a soft/adaptive flush instead of queueing it early) -- safe for
// multiple independent callers to each register their own, since every
// registered callback is notified, not just the most recent one.
const createDispatchGate = (concurrency: number) => {
    const queue: Array<() => Promise<void>> = [];
    let active = 0;
    // A list, not a single slot: this gate can be shared across several
    // independent callers (finalize/client-processing/processing-claim
    // batches all share one gate -- see uploadDispatchGateRef below), and
    // each can be waiting for a free slot at the same time. A single
    // `waiter` variable
    // would let the second registration silently clobber the first,
    // leaving that caller's batch waiting forever for a callback that will
    // never fire.
    const waiters: Array<() => void> = [];
    const pump = () => {
        while (active < concurrency && queue.length > 0) {
            const job = queue.shift()!;
            active += 1;
            job().finally(() => {
                active -= 1;
                // Notify every registered waiter, not just one -- run()'s own
                // queue/pump above is what actually enforces `concurrency` if
                // several of them all retry at once, so over-notifying here
                // is harmless.
                const toNotify = waiters.splice(0, waiters.length);
                toNotify.forEach((cb) => cb());
                pump();
            });
        }
    };
    return {
        hasFreeSlot: () => active < concurrency,
        run: (job: () => Promise<void>) => {
            queue.push(job);
            pump();
        },
        onNextFreeSlot: (cb: () => void) => {
            waiters.push(cb);
        },
    };
};

// Direct-to-blob uploads talk to Azure Blob over HTTP/1.1, where browsers cap
// concurrent connections per origin at ~6. Staging a file's blocks one at a time
// leaves ~5 of those idle, which is why a single large file crawls. We instead
// stage several blocks in flight and size the per-file concurrency so the total
// across active file lanes stays near this cap.
const TARGET_CONCURRENT_UPLOAD_BLOCKS = 6;

// A lane hands a transferred file to a background finalize and moves on, but that finalize first
// waits for the file's preparation, which runs only a few at a time. Without a bound the lanes
// run far ahead of it (600 files: ~480 waiting, a Pause then takes minutes to land because it
// waits for all of them). Lanes hold their next file while this many are still waiting on their
// preparation: the preparation gate stays busy, so the upload takes no longer, but Pause waits
// for ~this many. Files already in a finalize request don't count, so a slow server never
// throttles the lanes.
const MAX_FILES_AWAITING_PREPARATION = 24;
const PREPARATION_RECHECK_MS = 500;

// Cap the staging block size so files split into enough blocks for the parallel
// pool to engage. Very large blocks (the desktop profile uses tens of MB) would
// otherwise make a medium file a single block that can't be parallelised, and a
// huge block is also slow to retry on a flaky link. 8 MB is the well-worn sweet
// spot for browser block uploads. Slower-network profiles pick smaller chunks
// than this, so the cap only ever lowers the large desktop sizes.
const PARALLEL_UPLOAD_BLOCK_BYTES = 8 * MB;

// Starts at PARALLEL_UPLOAD_BLOCK_BYTES and follows the speed measured on the blocks already sent,
// so a fast link sends fewer, larger blocks. Constrained devices stay at 8 MB. A file picks its
// size once, when it starts, and a resumed file keeps the size it was staged with.
// uploadBlockMode 'fixed' (with uploadBlockBytes) switches the adaptation off.
const uploadBlockSizer = new UploadBlockSizer();
const currentUploadBlockBytes = (): number => {
    const config = getRuntimeConfig();
    if (config.uploadBlockMode === 'fixed') {
        return Math.max(512 * 1024, Math.min(MAX_BACKEND_UPLOAD_CHUNK_BYTES, config.uploadBlockBytes || PARALLEL_UPLOAD_BLOCK_BYTES));
    }
    return isConstrainedUploadDevice() ? PARALLEL_UPLOAD_BLOCK_BYTES : uploadBlockSizer.blockBytes();
};

// How many files upload at once. The profile gives the starting count; the controller then follows
// the committed bytes: it adds lanes while they raise the throughput, undoes a step that gained
// nothing and sheds lanes on failures or a sharp slowdown. Constrained devices, a start of 1 lane
// and uploadLaneMode 'fixed' keep the static count.
const MAX_DYNAMIC_UPLOAD_LANES = 20;
const uploadLaneController = new UploadLaneController();
const dynamicUploadLanesEnabled = (initialLanes: number): boolean =>
    getRuntimeConfig().uploadLaneMode !== 'fixed' && initialLanes >= 2 && !isConstrainedUploadDevice();
const reportUploadBlock = (bytes: number, ms: number, ok: boolean): void => {
    uploadBlockSizer.report({ bytes, ms, ok });
    uploadLaneController.report({ bytes, ok });
};

// A single file's block-staging loop (stageBlock/commitBlockList) goes straight
// to Blob Storage and never otherwise touches the backend between /upload/init
// and /upload/finalize. On a slow link a large file alone can run longer than
// the backend's quiet-upload detection window, which would wrongly treat the
// upload as finished while it's still genuinely transferring. This ping only
// fires while that loop is actually running (armed right before it starts,
// cleared the moment it ends either way) -- a fast file's loop finishes before
// the first tick, so the common case never sends anything extra.
// Show a just-finalized upload in the gallery before any index covers it (see
// services/justUploaded). The tile is a swatch unless the upload's own preparation already drew
// a thumbnail, which is reused as is: decoding every file again here would compete with
// hashing, transfer and preparation for the main thread.
const showJustUploaded = (filename: string, file: File, thumbnail?: Blob): void => {
    addJustUploaded({
        filename,
        captureDate: Number.isFinite(file.lastModified) && file.lastModified > 0 ? new Date(file.lastModified).toISOString() : null,
        thumbnailUrl: thumbnail ? URL.createObjectURL(thumbnail) : undefined,
    });
};

const UPLOAD_TRANSFER_HEARTBEAT_MS = 90_000;

// How many concurrent finalize-batch/client-processing/processing-claim
// calls the shared uploadDispatchGateRef allows AT ONCE, TOTAL, ACROSS ALL
// THREE. History: was capacity 2 (d8583a5, 2026-08-28), then briefly
// uncapped entirely -- both extremes measured badly on photostore-test's
// real backend (GUNICORN_WORKERS=1, GUNICORN_THREADS=4 per replica):
// capacity 2 topped out around 250-330/hr, while fully uncapped drove
// genuine 503/504s and 100-240s stalls even on that same known-stable
// backend config, because finalize_uploaded_file does real per-file Table
// Storage round-trips (not parallelizable across a single partition/GIL the
// way pure I/O wait is) and an unbounded frontend can throw far more
// concurrent load at that than the backend's per-replica thread pool can
// absorb. 8 matches the backend's own KEDA http-scaler concurrentRequests
// threshold (deploy/resources.bicep) -- enough concurrent load to reliably
// trigger scale-out without overwhelming a single replica before it does.
//
// 2026-08-29: init/finalize/client-processing used to each get their OWN
// gate at this same capacity -- up to 3x8=24 concurrent requests when all
// three phases overlapped (a normal pattern under sustained upload), 3x the
// number this comment's own reasoning was about. A live HAR capture caught
// it directly: sustained ~100% CPU across all 5 (max) replicas for 10+
// minutes, with latency (16-150s) showing zero correlation to how much work
// any individual request needed to do -- contention, not expensive work.
// Merged into one shared gate (uploadDispatchGateRef) so this number is
// actually the ceiling on total concurrent load, not per-phase.
//
// 2026-08-30: that fix (capacity 8, exactly matching the backend's KEDA
// concurrentRequests scale threshold) traded contention for a different
// problem -- total demand now essentially never EXCEEDS the scale-out
// threshold, so a sustained multi-hour upload sat flat at 2-3 replicas
// instead of the intended maxReplicas=5 (confirmed live: Replicas metric +
// a HAR capture showing 8-10 total concurrent backend requests spread across
// only 3 replicas the whole time). Raised to 20 (5 replicas x
// GUNICORN_THREADS=4) and the backend's threshold lowered to 4 (see
// resources.bicep) so real sustained demand now clearly exceeds the
// scale-out threshold instead of sitting flush with it.
//
// 2026-09-30: init-batch pulled back OUT of this shared gate into its own
// uploadInitGateRef (below) -- see that ref's comment for why. Lowered from
// 20 to 14 so the combined ceiling this whole comment history reasoned about
// (init + finalize + client-processing, all sharing backend capacity) stays
// unchanged at 20 (14 here + 6 in uploadInitGateRef), not silently raised.
const UPLOAD_DISPATCH_CONCURRENCY = 14;

// init-batch's dedicated gate. A live HAR on microsvcpoc-dev caught the
// failure mode the pre-2026-08-29 separate-gate design (see
// UPLOAD_DISPATCH_CONCURRENCY's history above) was guarding against:
// finalize-batch calls are slow (1-3s, dominated by real Table Storage
// writes) but don't block a lane -- a lane that's already PUT its bytes can
// move on the instant finalize is fired off, win or lose. init-batch calls
// are fast (measured 50-110ms) but DO block a lane -- no blob URL, no PUT.
// Sharing one gate meant a burst of finalize-batch calls filling every slot
// could leave zero slots for the init-batch call a about-to-start lane
// actually needed, stalling new blob PUTs for the full 1-3s finalize
// duration even though the real bottleneck (Table Storage) had nothing to
// do with starting a new transfer. The HAR showed this directly: PUTs
// arriving in bursts of exactly ~20 with ~2-3s of total silence between
// bursts, lining up with measured finalize-batch latency, on a connection
// independently confirmed fast (283Mbps) via speedtest. Capacity 6 matches
// TARGET_CONCURRENT_UPLOAD_BLOCKS -- no more than 6 lanes can usefully be
// blob-transferring at once anyway (HTTP/1.1 6-connections-per-origin cap),
// so init-batch never needs more than 6 concurrent backend calls to keep
// every real transfer slot fed.
const UPLOAD_INIT_DISPATCH_CONCURRENCY = 6;

// Shared IndexedDB-access concurrency for the upload resume cache (writing it
// in cacheUploadFilesForResume/attachSelectedFilesToPendingSession, and
// checking it in retryPersistedUploadSession) -- a 1000-file batch firing
// every idbPut/idbGet concurrently used to open ~1000 simultaneous IndexedDB
// connections at once, exactly the kind of burst that trips iOS Safari's much
// tighter per-tab memory/storage ceilings.
const IDB_RESUME_CACHE_CONCURRENCY = 4;

// Shared with the same two write sites above: even throttled to the
// concurrency above, a thousand-plus-photo mobile batch (each full-res
// HEIC/RAW file several MB+) still pushes gigabytes of blob writes through
// IndexedDB while competing for the same tight memory budget the upload
// itself needs -- iOS Safari kills the tab outright, with no JS error to
// catch. Cap the total bytes cached on constrained devices instead of
// skipping the feature outright, so small mobile uploads still get resume
// support.
const CONSTRAINED_DEVICE_CACHE_BUDGET_BYTES = 200 * MB;

// A fresh (non-queued) mobile Safari picker selection above this size was
// observed live to fail with zero network calls ever firing -- no upload
// endpoint hit, nothing logged, tab stays alive (see
// mobile-safari-large-batch-upload-crash memory). 937 files was the largest
// confirmed-reliable fresh selection; this is set a little below that as a
// margin of safety, not a precisely measured ceiling. Telling: the *same*
// device successfully handled 1300+ files when they were queued onto an
// already-running upload (deferred) rather than started immediately off a
// fresh pick -- consistent with an iOS memory-pressure window right after the
// native picker finishes transcoding a huge RAW/HEIC selection, which settles
// by the time a queued batch's turn comes up. Splitting a huge fresh
// selection into chunks and only starting the first one immediately (queuing
// the rest through the exact same deferred mechanism) gives every chunk after
// the first that same "settled" treatment.
//
// 2026-10-31: that iOS-Safari memory-pressure window is specific to
// isConstrainedUploadDevice() devices -- desktop has no analog, and the
// queue-stall fix below (a batch ending with leftover failures no longer
// blocks every later queued batch) removed the other reason to keep desktop
// chunks small. Desktop keeps chunking at all (rather than handing a 50k
// selection to one runUploadSession/one localStorage checkpoint blob) only to
// bound a single batch's in-memory bookkeeping and checkpoint size, not to
// dodge a known crash.
const MAX_FRESH_UPLOAD_BATCH_SIZE_MOBILE = 900;
const MAX_FRESH_UPLOAD_BATCH_SIZE_DESKTOP = 8000;
const getMaxFreshUploadBatchSize = (): number => (
    isConstrainedUploadDevice() ? MAX_FRESH_UPLOAD_BATCH_SIZE_MOBILE : MAX_FRESH_UPLOAD_BATCH_SIZE_DESKTOP
);

// Live-tested 2026-09-02: a single mobile Safari/iPadOS picker selection
// breaks around ~6000 files -- the native picker itself never hands files
// back to onChange (zero console/network activity, upstream of everything
// else in this file). There's no web API to cap the native picker's own
// selection count, so this rejects oversized selections after the fact
// instead, with a safety margin under the measured break point. This can't
// catch the failure mode it's actually named after (that one never reaches
// this code at all, since the picker returns nothing) -- it's a safety net
// for selections that DO make it back oversized, and gives a clear message
// instead of the alternative silent failure. See
// mobile-safari-large-batch-upload-crash memory.
const MAX_MOBILE_SELECTION_SIZE = 5000;
// Advised (not enforced -- the native picker can't be capped) batch size.
// iOS prepares every selected asset before the sheet closes; the simulator
// measured ~0.2 s/file, so ~300 closes in about a minute.
const MOBILE_PICK_BATCH_HINT = 300;

// A deliberate Cancel closes the native picker almost immediately (well
// under this); the picker returning zero files after sitting open longer
// than this is the same silent OS-level failure mode documented above (the
// picker itself never handing files back to onChange for an oversized
// selection) rather than the user just changing their mind. There's no way
// to tell these apart with certainty -- this is a heuristic, not a real
// signal -- but it's the only lever available to turn an otherwise-totally-
// silent failure into visible feedback instead of nothing.
const PICKER_LIKELY_FAILED_THRESHOLD_MS = 45000;
// Silence this long after Add on a phone/tablet shows the "iOS is preparing your selection" notice.
const PICKER_WAIT_NOTICE_DELAY_MS = 8000;

// A paused session (some files failed, none reselected/retried/discarded)
// left untouched this long is treated as abandoned rather than restored on
// the next app load. Left alone, it blocks every subsequent upload attempt
// forever (see startUpload's pendingUploadSession guard below) while keeping
// its still-cached IndexedDB blobs alive indefinitely -- up to
// CONSTRAINED_DEVICE_CACHE_BUDGET_BYTES per session on mobile, and unbounded
// on a device isConstrainedUploadDevice() fails to catch. Most users never
// find the Retry/Discard banner; auto-discarding after a day self-heals both
// problems instead of requiring that.
const STALE_UPLOAD_SESSION_MAX_AGE_MS = 24 * 60 * 60 * 1000;
// Wave bookkeeping in localStorage is only useful while a retry could still
// link to it; see pruneStaleWaveOperations.
const WAVE_RECORD_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

// The only intervention point that isn't gated on the native picker
// cooperating: warn *before* it opens, once per browser, rather than only
// reacting after the fact via MAX_MOBILE_SELECTION_SIZE above.
const MOBILE_SELECTION_TIP_STORAGE_KEY = 'photostore.upload.mobileSelectionTipShown';

// A file that fails mid-batch almost always still has its bytes available in
// this same tab right then (uploadSourceFilesRef/uploadHandlesRef are only
// cleared once the whole runUploadSession call finishes) -- unlike the manual
// Retry banner, which runs long after that cleanup and so frequently finds
// nothing left to retry (see mobile-safari-large-batch-upload-crash memory).
// Automatically retrying failed files a couple of times, still inside the
// same run, turns most transient failures (a flaky connection, a brief 503)
// into a non-event instead of a stuck paused session.
const AUTO_RETRY_MAX_ROUNDS = 2;
const AUTO_RETRY_DELAY_MS = 1500;

// Failed-file previews are stored as JPEG data URLs inside the persisted
// session (localStorage), so a run with many failures (e.g. the network
// dropped entirely) can't be allowed to balloon that unboundedly -- capped
// well under any realistic localStorage quota. Remaining failed files still
// show by name, just without a thumbnail.
const MAX_FAILED_FILE_PREVIEWS = 50;

// ---- Turbo mode --------------------------------------------------------------
// On-device processing normally drains one photo at a time to keep resource use
// gentle. Turbo trades that for throughput: it processes several photos at once,
// each running its own AI worker, so a multi-core machine finishes a backlog far
// faster at the cost of higher CPU/GPU/memory use. Opt-in and persisted.
const BROWSER_PROCESSING_TURBO_KEY = 'keepsake.browserProcessingTurbo';

const isBrowserProcessingTurboEnabled = (): boolean => {
    try {
        return window.localStorage.getItem(BROWSER_PROCESSING_TURBO_KEY) === '1';
    } catch {
        return false;
    }
};


// How many photos to process concurrently. Capped by both core count and device
// memory so a low-end device can't spawn enough concurrent model instances to
// crash the tab. Returns 1 (the original serial behaviour) when turbo is off.
//
// On top of that interactive-safe baseline, an unattended ramp (see
// unattendedProcessingScaler) adds more workers once the tab has been
// hidden/idle long enough that there's no interactive workload sharing the
// machine -- useful for draining a large backlog overnight. The ramp is
// capped separately (and lower on low-memory devices) and backs itself off
// if it turns out to be too aggressive for this specific machine.
const getBrowserProcessingConcurrency = (): number => {
    if (!isBrowserProcessingTurboEnabled()) {
        return 1;
    }
    const nav = navigator as Navigator & { deviceMemory?: number };
    const cores = typeof navigator.hardwareConcurrency === 'number' && navigator.hardwareConcurrency > 0
        ? navigator.hardwareConcurrency
        : 4;
    const memoryGb = typeof nav.deviceMemory === 'number' && nav.deviceMemory > 0 ? nav.deviceMemory : 4;
    const byCores = Math.min(Math.max(cores - 1, 2), 6);
    const byMemory = memoryGb <= 4 ? 2 : (memoryGb <= 8 ? 4 : 6);
    const baseline = Math.max(1, Math.min(byCores, byMemory));
    const unattendedCeiling = memoryGb <= 4 ? 3 : (memoryGb <= 8 ? 8 : 12);
    return Math.max(1, Math.min(baseline + getUnattendedConcurrencyBonus(), unattendedCeiling));
};

// How many pending photos to claim in one /upload/processing/pending round
// trip. Deliberately decoupled from lane count (concurrency) -- this is about
// minimizing repeat fetches and keeping each lane's persistent AI worker fed
// across a real batch, not about how many photos process at once.
const PENDING_PROCESSING_BATCH_SIZE = 40;

const WARMUP_POLL_INTERVAL_MS = 5000;
// Ceiling on how long the pre-picker upload warm-up (pollUntilWarm(warmUpload,
// ...)) is allowed to keep retrying every WARMUP_POLL_INTERVAL_MS. A cancelled
// native file picker never fires a reliable "cancelled" event in most
// browsers, so there's no clean signal to stop on -- without a ceiling this
// loop would ping /health forever after every single "Add" tap that doesn't
// lead to an upload, for the rest of the tab session. 2 minutes comfortably
// covers real picker dwell time (see MOBILE_SELECTION_TIP_STORAGE_KEY's own
// "can take a couple of minutes to close" note) while still letting an idle
// tab go quiet again well before BACKEND_KEEPALIVE_INTERVAL_MS-style always-on
// billing becomes a concern.
const UPLOAD_WARMUP_MAX_MS = 120000;
// The shared HTTP client's own timeout is 600s (createHttpClient's default)
// and a "no response" failure is retried up to COLD_START_RETRIES times with
// backoff (httpClient.ts) -- fine for real work, but catastrophic for a
// liveness ping: a warm-up request that merely *hangs* (a flaky mobile
// connection switching wifi/cellular, not a clean failure) could take up to
// ~50 minutes to ever settle. Every startUpload/requestUpload call made
// while it's stuck is silently blocked by uploadStartInProgressRef the whole
// time. This is a real ping, not real work -- give it its own short leash
// instead of inheriting the client-wide budget meant for actual data
// transfers. AbortSignal.timeout is supported iOS Safari 16+.
const WARMUP_REQUEST_TIMEOUT_MS = 8000;
const BACKEND_KEEPALIVE_INTERVAL_MS = 30000;
// requestUpload already fires a warm-up poll before the native picker opens
// (pollUntilWarm(warmUpload, ...)), and warmBackend/warmUpload both hit the
// exact same backend /health endpoint (APP_CONFIG_API_BASE_URL and
// APP_CONFIG_UPLOAD_BASE_URL are provisioned identically -- see
// deploy/resources.bicep). By the time a user taps "Done" on iOS, they've
// typically spent several seconds to a minute inside the native picker --
// long enough for that pre-picker probe to already prove the backend warm.
// startUpload used to re-probe from scratch anyway (a blocking round trip,
// PLUS a second one to get a clean, non-cold-start RTT reading), adding real
// wall-clock time to the "picker closed, nothing visibly happening yet"
// window users were reporting on iOS. Reusing a still-fresh reading skips
// both round trips entirely in the common case; this window just bounds how
// stale a reused reading is allowed to be.
const RTT_CACHE_MAX_AGE_MS = 45000;
// While a batch is draining, the keep-alive heartbeat worker drives the loop at
// this cadence so it keeps running at full speed in a hidden/minimized tab.
const BROWSER_PROCESSING_HEARTBEAT_INTERVAL_MS = 1000;
// Same storm as clustering (see CLUSTER_FLUSH_QUIET_MS): startBrowserProcessing
// drains in small batches and calls itself again only while there's continued
// progress, so the queue can look "empty" for a beat between individual photos
// (each detect+align+embed cycle takes real seconds) even mid-batch. Finalizing
// to "Processing photos finished" and clearing the notification the instant
// that happens produced a fresh "started" toast for every subsequent photo.
// Debounced the same way: only finalize after a real quiet period with no new
// completions.
const BROWSER_PROCESSING_FINALIZE_QUIET_MS = 15000;
const browserProcessingActionSteps: Record<BrowserProcessingAction, string[]> = {
    preview: ['preview'],
    thumbnails: ['thumbnail'],
    exif: ['exif'],
    ocr: ['ocr'],
    vision: ['ai_vision'],
    map: ['map_detection'],
    faces: ['face'],
};

// On-device AI steps that require the user to have loaded browser AI. Until then
// only baseline steps (thumbnail, exif, map geocode) run; these stay pending so
// they can be backfilled once the model is loaded.
const BROWSER_AI_GATED_STEPS = new Set(['ocr', 'ai_vision', 'face']);
const ALL_BROWSER_PROCESSING_STEPS = ['preview', 'thumbnail', 'exif', 'ocr', 'ai_vision', 'map_detection', 'face'];

// Restrict the steps a processing pass may run to what the current model state allows.
// When browser AI is available this is a no-op (returns the request unchanged, where
// null means "all steps"). When it isn't loaded, gated (on-device AI) steps are dropped
// so only baseline steps run; the gated steps stay pending for backfill once loaded.
const restrictStepsForModel = (requestedSteps: Set<string> | null, modelAvailable: boolean): Set<string> | null => {
    if (modelAvailable) {
        return requestedSteps;
    }
    const base = requestedSteps ? Array.from(requestedSteps) : ALL_BROWSER_PROCESSING_STEPS;
    return new Set(base.filter((step) => !BROWSER_AI_GATED_STEPS.has(step)));
};

// thumbnail/exif aren't on-device-AI-gated (no model dependency), but
// 'backend' mode still hands them to ipworker exclusively (see the matching
// processingMode checks inside runBrowserProcessing, PhotoGallery.tsx).
// Filtered out here too so this queue-picker doesn't download a photo (a
// real bandwidth cost -- see fetchProcessingBlob below) just to discover
// there's nothing left the browser can actually do with it.
const BACKEND_MODE_OWNED_STEPS = new Set(['preview', 'thumbnail', 'exif']);
const restrictStepsForProcessingMode = (requestedSteps: Set<string> | null, processingMode: string): Set<string> | null => {
    if (processingMode !== 'backend') {
        return requestedSteps;
    }
    const base = requestedSteps ? Array.from(requestedSteps) : ALL_BROWSER_PROCESSING_STEPS;
    return new Set(base.filter((step) => !BACKEND_MODE_OWNED_STEPS.has(step)));
};

const normalizeRotationDegrees = (value: unknown): number => {
    const rotation = Number(value || 0);
    if (!Number.isFinite(rotation)) {
        return 0;
    }
    return ((rotation % 360) + 360) % 360;
};

const waitForOnline = () => new Promise<void>((resolve) => {
    if (navigator.onLine) {
        resolve();
        return;
    }
    const onOnline = () => {
        window.removeEventListener('online', onOnline);
        resolve();
    };
    window.addEventListener('online', onOnline);
});

const isRetriableUploadError = (err: unknown): boolean => {
    const anyErr = err as any;
    const status = anyErr?.response?.status ?? anyErr?.statusCode ?? anyErr?.status;
    const code = anyErr?.code;
    if (status === 408 || status === 425 || status === 429 || status === 500 || status === 502 || status === 503 || status === 504) {
        return true;
    }
    return code === 'ECONNABORTED' || code === 'ERR_NETWORK' || code === 'REQUEST_SEND_ERROR' || !navigator.onLine;
};

const isAbortUploadError = (err: unknown): boolean => {
    const anyErr = err as any;
    return anyErr?.name === 'AbortError';
};

const buildRequestedBrowserProcessingSteps = (actions?: BrowserProcessingAction[]): Set<string> | null => {
    if (!actions || actions.length === 0) {
        return null;
    }
    const steps = new Set<string>();
    actions.forEach((action) => {
        browserProcessingActionSteps[action]?.forEach((step) => steps.add(step));
    });
    return steps.size > 0 ? steps : null;
};

const filterBrowserProcessingResult = (result: any, requestedSteps: Set<string> | null) => {
    if (!requestedSteps) {
        return result;
    }
    return {
        ...result,
        clientProcessing: Object.fromEntries(
            Object.entries(result?.clientProcessing || {}).filter(([step]) => requestedSteps.has(step)),
        ),
        clientProcessingReport: Array.isArray(result?.clientProcessingReport)
            ? result.clientProcessingReport.filter((item: any) => requestedSteps.has(String(item?.step || '')))
            : [],
    };
};

const uploadBrowserThumbnailDirectly = async (
    filename: string,
    result: any,
    thumbnailUploadUrl?: string,
    signal?: AbortSignal,
): Promise<boolean> => {
    const thumbnailPayload = result?.clientProcessing?.thumbnail;
    const thumbnailData = typeof thumbnailPayload?.data === 'string' ? thumbnailPayload.data : '';
    if (!thumbnailData) {
        return false;
    }
    if (!thumbnailUploadUrl) {
        throw new Error(`Thumbnail upload URL was not returned for ${filename}.`);
    }
    const thumbnailBlob = await dataUrlToBlob(thumbnailData);
    const BlockBlobClient = await loadBlockBlobClient();
    const thumbnailClient = new BlockBlobClient(thumbnailUploadUrl);
    await thumbnailClient.uploadData(thumbnailBlob, {
        abortSignal: signal,
        blobHTTPHeaders: {
            blobContentType: thumbnailBlob.type || 'image/jpeg',
        },
    });
    return true;
};

const browserProcessingTerminalStatuses = new Set(['done', 'no_data', 'deleted', 'skipped', 'unsupported', 'failed', 'timeout']);
const browserFaceRetryStatuses = new Set(['no_data', 'failed']);

const browserProcessingPayloadKey = (step: string): string => (
    step === 'ai_vision'
        ? 'aiVision'
        : step === 'map_detection'
            ? 'mapDetection'
            : step
);

const hasRunnableBrowserStep = (statuses: Record<string, unknown>, requestedSteps: Set<string> | null): boolean => {
    const steps = requestedSteps ? Array.from(requestedSteps) : ['thumbnail', 'exif', 'ocr', 'ai_vision', 'map_detection', 'face'];
    return steps.some((step) => {
        const status = String(statuses?.[browserProcessingPayloadKey(step)] || '').toLowerCase();
        if (step === 'face' && browserFaceRetryStatuses.has(status) && shouldRetryBrowserFaceProcessing(statuses)) {
            return true;
        }
        return !status || !browserProcessingTerminalStatuses.has(status);
    });
};

const buildBrowserProcessingFailureReport = (
    filename: string,
    statuses: Record<string, unknown>,
    requestedSteps: Set<string> | null,
    startedAt: number,
) => {
    const steps = requestedSteps ? Array.from(requestedSteps) : ['thumbnail', 'exif', 'ocr', 'ai_vision', 'map_detection', 'face'];
    return steps
        .filter((step) => {
            const status = String(statuses?.[browserProcessingPayloadKey(step)] || '').toLowerCase();
            return !status || !browserProcessingTerminalStatuses.has(status);
        })
        .map((step) => ({
            clientAssetId: `browser-${filename}`,
            step,
            status: 'failed',
            reason: 'unknown_error',
            durationMs: Math.max(0, Math.round(performance.now() - startedAt)),
            runtime: 'browser-processing-scheduler',
        }));
};

const shouldRetryBrowserFaceProcessing = (statuses: Record<string, unknown>): boolean => {
    const faceStatus = String(statuses?.face || statuses?.face_status || '').trim().toLowerCase();
    const faceDeferredReason = String(statuses?.faceDeferredReason || statuses?.clientFaceDeferredReason || '').trim().toLowerCase();
    if (faceDeferredReason === 'background_throttled') {
        return true;
    }
    if (!browserFaceRetryStatuses.has(faceStatus)) {
        return false;
    }
    const rawFaceCount = Number(statuses?.rawFaceCount ?? statuses?.faceRawCount ?? 0);
    const faceCount = Number(statuses?.faceCount ?? 0);
    return rawFaceCount > 0 || faceCount > 0;
};

// Face outcomes that mean "retry later" rather than "failed": the tab was
// background-throttled, or a detector/embedder model wasn't ready in time
// (cold-cache load timeout / still downloading). These are queued for retry
// when the tab regains focus or the browser AI model becomes available.
const DEFERRABLE_FACE_REASONS = new Set(['background_throttled', 'browser_ai_not_loaded', 'inference_timeout']);
const DEFERRABLE_FACE_FAILURE_STAGES = new Set(['background_throttled', 'timeout', 'model_load_failed', 'embedding_model_load_failed', 'face_api_load_failed']);

const isDeferrableFaceResult = (result: any): boolean => {
    const facePayload = result?.clientProcessing?.face;
    if (facePayload && typeof facePayload === 'object') {
        if (DEFERRABLE_FACE_REASONS.has(String(facePayload.deferredReason || '').toLowerCase())
            || DEFERRABLE_FACE_FAILURE_STAGES.has(String(facePayload.faceFailureStage || '').toLowerCase())) {
            return true;
        }
    }
    return Array.isArray(result?.clientProcessingReport)
        && result.clientProcessingReport.some((item: any) => {
            if (String(item?.step || '') !== 'face') {
                return false;
            }
            return DEFERRABLE_FACE_REASONS.has(String(item?.reason || '').toLowerCase())
                || DEFERRABLE_FACE_FAILURE_STAGES.has(String(item?.faceFailureStage || '').toLowerCase());
        });
};

const formatBrowserProcessingNotificationDetails = (
    processedCount: number,
    totalCount: number,
    failedCount: number,
    status?: string,
) => {
    const details: string[] = [];
    if (status) {
        details.push(status.endsWith('.') ? status : `${status}.`);
    }
    details.push(`Processed ${processedCount}/${plural(totalCount, 'photo')}.`);
    if (failedCount > 0) {
        details.push(`Failed ${failedCount}.`);
    }
    return details.join(' ');
};

export const AppServicesProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
    const [notifications, setNotifications] = useState<AppNotification[]>([]);
    // The latest list, for code that must find an upload's existing entry (see UploadStory).
    const notificationsRef = useRef<AppNotification[]>([]);
    notificationsRef.current = notifications;
    const [uploading, setUploading] = useState<boolean>(false);
    const [uploadProgress, setUploadProgress] = useState<UploadProgress | null>(null);
    const [uploadCheckProgress, setUploadCheckProgress] = useState<{ checked: number; total: number } | null>(null);
    // True from the moment runUploadSession flips `uploading` false early
    // (all bytes transferred) until its background finalize/retry tail
    // actually finishes -- distinct from `uploading` specifically so the
    // queued-batch drain effect below doesn't start a new session while
    // isResumingUploadRef.current is still held (which would silently no-op
    // against runUploadSession's own re-entrancy guard). isResumingUploadRef
    // itself isn't usable here since it's a ref -- effects don't re-run when
    // a ref changes, only when real state does.
    const [backgroundUploadTailActive, setBackgroundUploadTailActive] = useState<boolean>(false);
    const [pendingUploadSession, setPendingUploadSession] = useState<PersistedUploadSession | null>(null);
    // Live mirror of pendingUploadSession for startUpload's re-entrancy guard.
    // React-state closures go stale inside a long async chain (e.g.
    // handleUploadSelection awaits retryPersistedUploadSession -- which clears
    // pendingUploadSession via setState -- then calls startUpload for files
    // that weren't part of the paused session; that startUpload closure was
    // created before the clear, so the plain state variable would still read
    // the OLD truthy session and wrongly bail with "Upload already starting").
    const pendingUploadSessionRef = useRef<PersistedUploadSession | null>(null);
    useEffect(() => {
        pendingUploadSessionRef.current = pendingUploadSession;
    }, [pendingUploadSession]);
    const setPendingUploadSessionLive = useCallback((session: PersistedUploadSession | null) => {
        pendingUploadSessionRef.current = session;
        setPendingUploadSession(session);
    }, []);
    const [browserAiModelState, setBrowserAiModelState] = useState<SharedBrowserAiModelState>({
        status: 'checking',
        modelAvailability: 'skipped',
        modelCacheStatus: 'miss',
        runtime: 'browser-ai-worker',
    });
    // Only meaningful while browserAiModelState.status === 'loading'; tracks how far a
    // cold (uncached) download+warm-up has gotten so the UI can show real progress
    // instead of an indeterminate spinner for up to ~90s.
    const [browserAiLoadProgress, setBrowserAiLoadProgress] = useState<BrowserAiLoadStage | null>(null);
    // True once the one-time "has this account's derived index ever been
    // built" check is back; starts null ("not checked yet") -- NOT true --
    // so Shell holds off mounting Gallery/Explore/People/Albums (StoreProvider's
    // own mount effects fire unconditionally) until that single round trip
    // resolves. Defaulting to true would let everything mount immediately on
    // every load, firing each page's own data call before this ever resolves
    // -- the concurrent cold-start pile-up this gate exists to prevent (same
    // shape as the existing !authReady gate above). It is deliberately NOT a
    // "wait for the index build to finish" gate -- see the effect below.
    const [libraryIndexReady, setLibraryIndexReady] = useState<boolean | null>(null);

    // Fires once per session (this provider only mounts once signed in): asks
    // BACKEND whether this account's derived index files already exist (GET
    // /api/photos/index-status -- a cheap manifest read, no table scan), then
    // immediately unblocks the app either way. A cold/dirty account also
    // kicks the TOOLS role to (re)build its indexes (POST /api/tools/indexes/
    // build), but strictly fire-and-forget: the frontend never awaits it, polls
    // its progress, or blocks the UI on its outcome. Index building is a
    // backend-owned background job -- each page's own data route already has
    // its own cold/dirty-index fallback (/photos/timeline, /explore, etc.), so
    // there is nothing for the UI to gate on beyond this one existence check.
    useEffect(() => {
        if (!isLikelyAuthenticated()) {
            return;
        }
        // Independent of index readiness below -- keeps the media token from
        // ever reaching its short server-side TTL during active use.
        startMediaTokenAutoRefresh();
        let cancelled = false;
        void (async () => {
            const status = await get<{ ready?: boolean; building?: boolean }>('/api/photos/index-status').catch(() => null);
            if (cancelled) return;
            setLibraryIndexReady(true);
            if (status && (!status.ready || status.building)) {
                reportIndexBuilding('session', true);
            }
            if (status && !status.ready) {
                void postTools('/api/tools/indexes/build', {}).catch(() => null);
            } else if (status?.ready) {
                // Prebuilt indexes exist: start both downloads now, in parallel,
                // so they are warm (and in IndexedDB) before the gallery or
                // search ask for them. Fire-and-forget -- each loader already
                // dedupes in-flight work and swallows its own failures.
                void preloadLocalIndexes();
            }
        })();
        return () => {
            cancelled = true;
        };
    }, []);

    const warmEndpoint = useCallback(async (
        runner: () => Promise<any>,
        inFlightRef: React.MutableRefObject<boolean>,
    ) => {
        if (inFlightRef.current) {
            return true;
        }
        inFlightRef.current = true;
        const startedAt = performance.now();
        try {
            await runner();
            // Only a real, uncontended call is a trustworthy RTT sample --
            // the inFlightRef check above already excludes dedup
            // short-circuits from ever reaching here.
            lastWarmProbeRef.current = { ms: performance.now() - startedAt, at: Date.now() };
            return true;
        } catch {
            return false;
        } finally {
            inFlightRef.current = false;
        }
    }, []);

    const pollUntilWarm = useCallback(async (
        runner: () => Promise<any>,
        inFlightRef: React.MutableRefObject<boolean>,
        stopRef?: React.MutableRefObject<boolean>,
    ) => {
        if (!navigator.onLine) {
            await waitForOnline();
        }
        while (!stopRef?.current) {
            const ok = await warmEndpoint(runner, inFlightRef);
            if (ok) {
                return;
            }
            await sleep(WARMUP_POLL_INTERVAL_MS);
        }
    }, [warmEndpoint]);

    const warmBackend = useCallback(() => (
        get('/health', { signal: AbortSignal.timeout(WARMUP_REQUEST_TIMEOUT_MS) }).then(() => undefined)
    ), []);
    const warmUpload = useCallback(() => (
        getUpload('/health', { signal: AbortSignal.timeout(WARMUP_REQUEST_TIMEOUT_MS) }).then(() => undefined)
    ), []);
    // Stops the pre-picker upload warm-up poll as soon as we know its outcome
    // (files handed back, or the picker resolved with nothing) instead of
    // waiting out the full UPLOAD_WARMUP_MAX_MS ceiling in the common case.
    const stopUploadWarmup = useCallback(() => {
        uploadWarmupStopRef.current = true;
        if (uploadWarmupStopTimerRef.current !== null) {
            window.clearTimeout(uploadWarmupStopTimerRef.current);
            uploadWarmupStopTimerRef.current = null;
        }
    }, []);
    const armUploadWarmupCeiling = useCallback(() => {
        uploadWarmupStopRef.current = false;
        if (uploadWarmupStopTimerRef.current !== null) {
            window.clearTimeout(uploadWarmupStopTimerRef.current);
        }
        uploadWarmupStopTimerRef.current = window.setTimeout(() => {
            uploadWarmupStopRef.current = true;
            uploadWarmupStopTimerRef.current = null;
        }, UPLOAD_WARMUP_MAX_MS);
    }, []);
    const startBackendKeepalive = useCallback(() => {
        if (backendKeepaliveTimerRef.current !== null) {
            return;
        }
        void warmEndpoint(warmBackend, backendWarmupInFlightRef);
        backendKeepaliveTimerRef.current = window.setInterval(() => {
            void warmEndpoint(warmBackend, backendWarmupInFlightRef);
        }, BACKEND_KEEPALIVE_INTERVAL_MS);
    }, [warmBackend, warmEndpoint]);

    const stopBackendKeepalive = useCallback(() => {
        if (backendKeepaliveTimerRef.current !== null) {
            window.clearInterval(backendKeepaliveTimerRef.current);
            backendKeepaliveTimerRef.current = null;
        }
    }, []);

    const uploadInputRef = useRef<HTMLInputElement | null>(null);
    // Timestamp of the most recent classic-picker uploadInputRef.click() --
    // used only to tell a fast, deliberate Cancel apart from the picker
    // coming back with zero files after sitting open a long time (see the
    // PICKER_LIKELY_FAILED_THRESHOLD_MS usage in handleUploadSelection).
    // Nothing in this file runs between click() and onChange firing -- the
    // native picker is a full-screen modal on iOS, so this is the only
    // signal available about that gap at all.
    const pickerOpenedAtRef = useRef<number | null>(null);
    // iOS hands a large selection over one asset at a time after the checkmark, and the page hears nothing
    // until it is done (minutes for thousands of photos), so say so instead of leaving a silent gap.
    const [pickerWaitNotice, setPickerWaitNotice] = useState(false);
    const pickerWaitTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const clearPickerWait = useCallback(() => {
        if (pickerWaitTimerRef.current !== null) clearTimeout(pickerWaitTimerRef.current);
        pickerWaitTimerRef.current = null;
        setPickerWaitNotice(false);
    }, []);
    const pickerAccept = useMemo(() => uploadPickerAccept(), []);
    useEffect(() => () => { if (pickerWaitTimerRef.current !== null) clearTimeout(pickerWaitTimerRef.current); }, []);
    // Mirrors the `uploading` state synchronously (no render-commit delay), so
    // startBrowserProcessing's automatic-pull gate can check it mid-tick without
    // a stale closure. Written directly alongside every setUploading(...) call
    // rather than via a useEffect on `uploading` -- see the gate in
    // startBrowserProcessing for why the ordering matters.
    const uploadingRef = useRef<boolean>(false);
    // Filenames whose /upload/finalize just succeeded in this tab session --
    // checked (and consumed) by fetchConvertedRawPreview's callers to skip a
    // guaranteed-to-404/503 backend preview-conversion request: the backend
    // cannot possibly have a cached converted preview yet for a file that was
    // just uploaded, and every failed attempt also enqueues a background
    // preview-generation job that competes with the upload burst for backend
    // CPU (see 2026-08-30 investigation). Each filename is removed after its
    // first skip, so any later genuine reprocessing (stale-version requeue,
    // manual repair) tries the backend preview normally.
    const freshlyUploadedFilenamesRef = useRef<Set<string>>(new Set());
    const uploadSessionRef = useRef<PersistedUploadSession | null>(null);
    const uploadSessionStoreRef = useRef<UploadSessionStore | null>(null);
    if (!uploadSessionStoreRef.current) {
        uploadSessionStoreRef.current = new UploadSessionStore(() => localStorage, UPLOAD_SESSION_STORAGE_KEY);
    }
    const discardedUploadSessionIdsRef = useRef<Set<string>>(new Set());
    const isResumingUploadRef = useRef<boolean>(false);
    const retryInFlightRef = useRef<boolean>(false);
    const [retryingUpload, setRetryingUpload] = useState<boolean>(false);
    const uploadRunGenerationRef = useRef<number>(0);
    const uploadStartInProgressRef = useRef<boolean>(false);
    const uploadSourceFilesRef = useRef<Map<string, File>>(new Map());
    // Selection preflight hashes only need to survive this tab's active run.
    // Keeping them out of PersistedUploadSession avoids inflating localStorage
    // for large selections; resumed uploads simply hash the file again.
    const uploadPrecomputedHashesRef = useRef<Map<string, string>>(new Map());
    // Mirrors uploadSourceFilesRef but for FileSystemFileHandle-backed
    // selections (Chrome/Edge desktop only, see fileSystemAccess.ts) --
    // cleared alongside it once a session concludes, since the durable
    // source of truth for resuming beyond this tab session is IndexedDB
    // (cacheUploadFilesForResume persists these handles there too).
    const uploadHandlesRef = useRef<Map<string, FileSystemFileHandle>>(new Map());
    const uploadStopRequestedRef = useRef<boolean>(false);
    // Pause/Cancel: no new file is started, but files already in flight finish and the wave is formed.
    const uploadDrainRequestedRef = useRef<boolean>(false);
    const [pausingUpload, setPausingUpload] = useState(false);
    const uploadDiscardInProgressRef = useRef(false);
    const uploadAbortControllersRef = useRef<Set<AbortController>>(new Set());
    // A hash is claimed until its leader reaches durable server finalization.
    // Followers wait for that result: success lets them skip without staging
    // bytes, while failure releases one of them to become the next leader.
    const activeUploadHashClaimsRef = useRef<Map<string, {
        result: Promise<{ finalized: boolean; filename?: string }>;
        settle: (result: { finalized: boolean; filename?: string }) => void;
    }>>(new Map());
    const uploadRetryStopRef = useRef(new AbortController());
    // Hashes learned in this tab survive batch boundaries; downloaded library
    // hashes live separately so each refresh replaces, rather than accumulates, them.
    const knownHashesRef = useRef<Map<string, string>>(new Map());
    const libraryHashesRef = useRef<Map<string, string>>(new Map());
    const libraryHashFetchGenerationRef = useRef(0);
    const libraryHashFetchedAtRef = useRef<number | null>(null);
    const libraryHashFetchRef = useRef<{ promise: Promise<number>; controller: AbortController } | null>(null);
    const pickerHashPrefetchRef = useRef<{ startedAt: number; promise: Promise<number> } | null>(null);
    useEffect(() => () => {
        libraryHashFetchGenerationRef.current += 1;
        libraryHashFetchRef.current?.controller.abort();
    }, []);
    // Coalesces concurrent /upload/init calls (one per upload lane) into
    // /upload/init-batch requests -- see requestBatchedInit below.
    const pendingBatchInitRef = useRef<Array<{
        fileMeta: PersistedUploadFile;
        session: PersistedUploadSession;
        totalSize: number;
        sha256: string;
        queuedAt?: number;
        resolve: (value: any) => void;
        reject: (err: unknown) => void;
    }>>([]);
    const batchInitDebounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const batchInitMaxWaitTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    // Coalesces concurrent /upload/finalize calls (one per just-committed
    // upload, fired from the background finalizeUploadedFile task -- see
    // runUploadSession) into /upload/finalize-batch requests -- see
    // requestBatchedFinalize below. Mirrors pendingBatchInitRef/flushInitBatch.
    const pendingBatchFinalizeRef = useRef<Array<{
        filename: string;
        uploadId: string;
        totalSize: number;
        contentType: string;
        sha256: string;
        clientProcessing?: unknown;
        clientProcessingReport?: unknown;
        clientAssetId?: string;
        blobName?: string;
        clientLastModified?: number;
        clientMetadata?: UploadMetadataDescriptor;
        preparationReport?: PreparedUpload['preparationReport'];
        uploadBatchId?: string;
        waveSessionId?: string;
        waveItemId?: string;
        resolve: (value: any) => void;
        reject: (err: unknown) => void;
    }>>([]);
    const batchFinalizeDebounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    const finalizeInFlightRef = useRef(0);
    const finalizeLastCallMsRef = useRef<number | null>(null);
    const batchFinalizeMaxWaitTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
    // flushInitBatch/flushFinalizeBatch use their gate for more than a plain
    // concurrency cap: when no slot is free, they leave the pending batch
    // OPEN (see the `force` parameter) instead of queueing a same-moment
    // snapshot behind the busy slots. New arrivals keep piling into that
    // still-open batch until a slot actually frees up, at which point
    // whatever accumulated gets sent as ONE call. Without this, a live HAR
    // -- taken AFTER a concurrency cap alone was live -- still showed
    // batches stuck at ~1 file/call: the old fixed debounce/max-wait timers
    // fired and snapshotted on their own clock regardless of whether a slot
    // was free, so under backend congestion they mostly just queued a
    // stream of singleton batches one slot-turn behind each other, never
    // actually letting arrivals coalesce. Gating snapshot timing on slot
    // availability (not just gating the dispatch) is what turns backend
    // slowness into fewer, bigger batches instead of many small queued ones.
    //
    // finalize-batch, client-processing, and processing-claim/heartbeat
    // share ONE gate (uploadDispatchGateRef) -- not three separate ones.
    // They used to each get their own createDispatchGate(N) instance, which
    // meant up to 3xN concurrent requests in flight at once when all three
    // phases overlap during a sustained upload (a real, common pattern). A
    // live HAR capture confirmed the cost: sustained ~100% CPU across all 5
    // (max) replicas for 10+ minutes, with per-request latency (16-150s)
    // showing zero correlation to how much work any individual request
    // actually had to do -- the signature of contention, not expensive
    // work. Sharing one gate caps their combined load at
    // UPLOAD_DISPATCH_CONCURRENCY regardless of which phase(s) contribute.
    const uploadDispatchGateRef = useRef(createDispatchGate(UPLOAD_DISPATCH_CONCURRENCY));
    // init-batch does NOT share the gate above -- see
    // UPLOAD_INIT_DISPATCH_CONCURRENCY's comment for why: unlike finalize/
    // client-processing, an init-batch call blocks a lane from starting its
    // blob PUT, so it can never be safe to let it queue behind a burst of
    // slow-but-non-blocking finalize-batch calls filling every shared slot.
    const uploadInitGateRef = useRef(createDispatchGate(UPLOAD_INIT_DISPATCH_CONCURRENCY));
    // Files picked (e.g. from a second folder) while a batch is already
    // uploading. Drained one batch at a time by the effect below once the
    // active session finishes cleanly -- see queuedUploadBatchesRef usage.
    const queuedUploadBatchesRef = useRef<File[][]>([]);
    const [queuedUploadFileCount, setQueuedUploadFileCount] = useState<number>(0);
    // Names of files dropped (not blocking-paused) because their batch wasn't
    // the wave's last one -- see runUploadSession's pause branch. Surfaced
    // once as a single summary when the whole queue finally drains, instead
    // of either losing them silently or freezing every later batch on them.
    const waveDeferredFailuresRef = useRef<string[]>([]);
    const [uploadQueueDrainSignal, setUploadQueueDrainSignal] = useState<number>(0);
    const backendKeepaliveTimerRef = useRef<number | null>(null);
    const backendWarmupInFlightRef = useRef<boolean>(false);
    const uploadWarmupInFlightRef = useRef<boolean>(false);
    const uploadWarmupStopRef = useRef<boolean>(false);
    const uploadWarmupStopTimerRef = useRef<number | null>(null);
    // Last real (non-dedup-shortcircuited) health-probe RTT, from ANY caller
    // of warmEndpoint -- the pre-picker poll, the background keepalive, or
    // startUpload's own probe. Since warmBackend/warmUpload hit the same
    // backend endpoint, a recent reading from one is just as valid for the
    // other. See RTT_CACHE_MAX_AGE_MS above for how this gets reused.
    const lastWarmProbeRef = useRef<{ ms: number; at: number } | null>(null);
    const autoResumeAttemptedRef = useRef<boolean>(false);
    const browserAiModelStateRef = useRef<SharedBrowserAiModelState>(browserAiModelState);
    const browserAiLoadInFlightRef = useRef<boolean>(false);
    const uploadCompletionHandlersRef = useRef<Set<() => void | Promise<void>>>(new Set());
    const dataRefreshHandlersRef = useRef<Set<() => void | Promise<void>>>(new Set());
    const dataRefreshTimerRef = useRef<number | null>(null);
    const uploadErrorHandlerRef = useRef<((message: string | null) => void) | null>(null);
    const browserProcessingStartInFlightRef = useRef<boolean>(false);
    const browserProcessingCancelRef = useRef<boolean>(false);
    const browserProcessingTimerRef = useRef<number | null>(null);
    const browserProcessingPollDelayRef = useRef<number>(30000);
    const browserProcessingDeferredRef = useRef<Map<string, number>>(new Map());
    const browserProcessingNotificationRef = useRef<BrowserProcessingNotificationState | null>(null);
    // Pending debounced "finished" finalize (see BROWSER_PROCESSING_FINALIZE_QUIET_MS).
    const browserProcessingFinalizeTimerRef = useRef<number | null>(null);
    const keepAliveRef = useRef<BackgroundKeepAlive | null>(null);
    const pumpBrowserProcessingRef = useRef<(() => void) | null>(null);
    // True while a browser-processing batch has actual pending work to drain
    // and on-device AI is available. Driven by the BackgroundKeepAlive instance
    // (see keepAliveRef) via onStateChange; used to keep the backend warm during
    // a batch, show a "Processing in background" status, and gate the heartbeat
    // worker + screen wake lock that keep the batch draining in a hidden/
    // minimized tab.
    const [browserProcessingActive, setBrowserProcessingActive] = useState<boolean>(false);

    const addNotification = useCallback((title: string, details: string, progress?: UploadProgress, group?: string) => {
        const id = group ? `group:${group}` : `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const created: AppNotification = {
            id,
            title,
            details,
            timestamp: Date.now(),
            unread: true,
            progress,
        };
        setNotifications((prev) => [created, ...prev.filter(notification => notification.id !== id)].slice(0, MAX_NOTIFICATION_HISTORY));
        return id;
    }, []);

    const updateNotification = useCallback((id: string, updates: Partial<AppNotification>) => {
        setNotifications((prev) => prev.map((notification) => (
            notification.id === id
                ? { ...notification, ...updates, unread: true, timestamp: Date.now() }
                : notification
        )));
    }, []);

    // An upload keeps one entry for its whole life. A cancel or discard ends that same entry
    // instead of adding a second one. Returns false when the upload has no entry yet.
    const markUploadCancelled = useCallback((sessionId: string, notAdded?: number) => {
        const entry = notificationsRef.current.find((n) => n.story?.sessionId === sessionId);
        if (!entry?.story) return false;
        const added = entry.progress?.uploadedCount ?? 0;
        const left = notAdded ?? Math.max(0, (entry.progress?.totalCount ?? 0) - added);
        updateNotification(entry.id, {
            title: 'Upload cancelled',
            details: `${added} added, ${left} not. The added photos stay in your library.`,
            progress: undefined,
            story: { ...entry.story, state: 'cancelled', cancelledAt: Date.now() },
        });
        return true;
    }, [updateNotification]);

    // Notification history survives reloads (IndexedDB, scoped to the session's
    // account/library). Hydrate once, then mirror every change. Saving waits
    // for hydration so the initial empty list can't overwrite stored history.
    const notificationHistoryScopeRef = useRef<string | null>(null);
    useEffect(() => {
        let disposed = false;
        const scope = sessionScope();
        void (async () => {
            const history = await loadNotificationHistory(scope);
            if (disposed) return;
            notificationHistoryScopeRef.current = scope;
            if (history.length > 0) {
                setNotifications((live) => mergeNotificationHistory(live, history));
            } else {
                // Nothing stored, but live items added before hydration finished
                // still need their first save.
                setNotifications((live) => [...live]);
            }
            void pruneNotificationHistory();
        })();
        return () => { disposed = true; };
    }, []);
    useEffect(() => {
        const scope = notificationHistoryScopeRef.current;
        if (scope === null || scope !== sessionScope()) return undefined;
        const timer = window.setTimeout(() => { void saveNotificationHistory(scope, notifications); }, 500);
        return () => window.clearTimeout(timer);
    }, [notifications]);

    // Popup-style feedback (showToast, the prototype store's toast) is mirrored
    // into the panel through this sink so nothing is popup-only.
    useEffect(() => setNotificationSink((title, details, action) => {
        const id = addNotification(title, details);
        if (action) {
            setNotifications((prev) => prev.map((n) => (n.id === id ? { ...n, action } : n)));
        }
    }), [addNotification]);

    // --- Background job completion notifier ---------------------------------
    // Long-running worker jobs (reclustering, "find more faces", library
    // cleanup, preview generation) record their lifecycle server-side. While Tools
    // is mounted, we poll for finished ones and surface each exactly once in the bell (+ a toast for
    // the higher-signal kinds). See services/jobNotifications for the contract.
    const toolsPageMountedRef = useRef(false);
    const jobPollTimerRef = useRef<number | null>(null);
    const jobPollInFlightRef = useRef<boolean>(false);
    // Guards startJobPolling itself against a second caller racing in before the
    // first has finished setting up jobPollTimerRef — see startJobPolling below.
    const jobPollStartingRef = useRef<boolean>(false);
    const jobPollRequestedUntilRef = useRef(0);
    const jobPollHadActiveRef = useRef(false);
    const notifiedJobIdsRef = useRef<Set<string>>(loadSeenJobIds());
    const indexNotificationTimesRef = useRef<Map<string, number>>(new Map());
    // In-flight jobs from the latest poll, surfaced to the UI for live progress.
    const [activeJobs, setActiveJobs] = useState<JobStatusRecord[]>([]);
    // Buffered clustering-kind completions awaiting a coalesced bell + toast,
    // flushed after CLUSTER_FLUSH_QUIET_MS of no new completions (see
    // scheduleClusterFlush).
    const pendingClusterCompletionsRef = useRef<Array<{ title: string; detail: string; failed: boolean }>>([]);
    const clusterFlushTimerRef = useRef<number | null>(null);
    // Whether the latest poll saw an ipwork (backend/both processing mode)
    // job still queued/running -- see scheduleClusterFlush below. This is the
    // backend-mode equivalent of browserProcessingNotificationRef: as long as
    // ipworker still has photos left to process, more per-photo clustering
    // completions are likely still coming.
    const ipworkJobsInFlightRef = useRef<boolean>(false);
    // Id of the standalone "server processing" bell notification, distinct from
    // browserProcessingNotificationRef -- surfaces backend/ipworker activity on
    // its own even when the browser is concurrently processing the same batch
    // (processingMode 'both'), instead of folding it into the browser
    // notification's text. There is no reliable total/remaining count for
    // ipwork jobs (see ipworkActivityLabel's comment: /api/jobs/status caps at
    // 50 rows), so this is presence-only -- started/finished, no progress bar.
    const ipworkProcessingNotificationIdRef = useRef<string | null>(null);
    // Pending debounced "finished" finalize for the above (see
    // IPWORK_PROCESSING_FINALIZE_QUIET_MS).
    const ipworkProcessingFinalizeTimerRef = useRef<number | null>(null);

    // Server-side work (photo processing, index builds, people grouping) finished: the indexes the
    // browser downloaded at session start are now stale. Bursts of completions collapse into one refresh.
    const scheduleDataRefresh = useCallback((delayMs = 3000) => {
        if (dataRefreshTimerRef.current !== null) {
            if (delayMs > 0) return; // Bursts must not postpone refresh indefinitely.
            window.clearTimeout(dataRefreshTimerRef.current);
        }
        dataRefreshTimerRef.current = window.setTimeout(() => {
            dataRefreshTimerRef.current = null;
            Array.from(dataRefreshHandlersRef.current).forEach((handler) => {
                void Promise.resolve().then(handler).catch(() => undefined);
            });
        }, delayMs);
    }, []);

    const indexPushLiveRef = useRef(false);
    const processingNudgeRef = useRef<(() => void) | null>(null);
    useEffect(() => startIndexReadyPush(() => scheduleDataRefresh(0), {
        onProcessing: () => { processingNudgeRef.current?.(); signalProcessing(); },
        onProgress: () => signalProcessing(),
        onConnection: (connected) => {
            indexPushLiveRef.current = connected;
            setProcessingPushLive(connected);
            // Coming up may follow a missed advisory: read the summary once.
            if (connected) processingNudgeRef.current?.();
        },
    }), [scheduleDataRefresh]);

    const flushClusterCompletions = useCallback(() => {
        if (clusterFlushTimerRef.current !== null) {
            window.clearTimeout(clusterFlushTimerRef.current);
            clusterFlushTimerRef.current = null;
        }
        const pending = pendingClusterCompletionsRef.current;
        pendingClusterCompletionsRef.current = [];
        if (pending.length === 0) {
            return;
        }
        if (pending.length === 1) {
            const only = pending[0];
            addNotification(only.title, only.detail);
            showToast(only.detail ? `${only.title} — ${only.detail}` : only.title, {
                variant: only.failed ? 'error' : 'default',
                panel: false,
            });
            return;
        }
        const failedCount = pending.filter((entry) => entry.failed).length;
        const summary = failedCount > 0
            ? `Finished ${pending.length} background people updates (${failedCount} failed).`
            : `Finished ${pending.length} background people updates.`;
        addNotification('People grouping finished', summary);
        showToast(summary, { variant: failedCount > 0 ? 'error' : 'default', panel: false });
    }, [addNotification]);

    // Pushes the flush out to CLUSTER_FLUSH_QUIET_MS from now. Called each time
    // a new clustering completion is buffered, so a steady trickle of separate
    // jobs (spaced further apart than one poll interval, but closer together
    // than the quiet window) keeps deferring the flush instead of each one
    // settling into its own toast.
    // A fixed quiet-time alone isn't reliable here: real gaps between
    // individual clustering-job completions during an active upload session
    // are highly variable (measured 25s-400s+ depending on upload/network
    // pace), so any single timeout either fires too early during a slow
    // stretch (spamming one toast per job -- what CLUSTER_FLUSH_QUIET_MS=40s
    // alone still did) or is so long it delays a genuinely isolated action's
    // toast unacceptably. Instead of guessing from elapsed time, defer to
    // browser processing's own (already-debounced) notification lifecycle as
    // the authoritative "is there more coming" signal: clustering is always a
    // downstream consequence of photo processing, so if processing is still
    // considered active, just check again later rather than flushing yet.
    // Processing-unrelated clustering (Repair people clusters, Find more
    // faces) has no active processing notification to wait on, so it flushes
    // on the same quiet-time schedule as before, unaffected.
    const scheduleClusterFlush = useCallback(() => {
        if (clusterFlushTimerRef.current !== null) {
            window.clearTimeout(clusterFlushTimerRef.current);
        }
        clusterFlushTimerRef.current = window.setTimeout(() => {
            clusterFlushTimerRef.current = null;
            if (browserProcessingNotificationRef.current !== null || ipworkJobsInFlightRef.current) {
                scheduleClusterFlush();
                return;
            }
            flushClusterCompletions();
        }, CLUSTER_FLUSH_QUIET_MS);
    }, [flushClusterCompletions]);

    const pollJobStatusesOnce = useCallback(async (): Promise<boolean> => {
        if (!toolsPageMountedRef.current || !hasForegroundDemand()) return false;
        // Resolves to whether any jobs are still in flight (so the caller knows
        // whether to keep polling).
        if (jobPollInFlightRef.current) {
            return true;
        }
        if (!isLikelyAuthenticated() || !navigator.onLine) {
            return false;
        }
        jobPollInFlightRef.current = true;
        try {
            const jobs = await fetchJobStatuses();
            if (!toolsPageMountedRef.current) return false;
            const seen = notifiedJobIdsRef.current;
            const inFlight: JobStatusRecord[] = [];
            let active = false;
            let changed = false;
            let finishedServerWork = false;
            let finishedIndexWork = false;
            let bulkMutationFinished = false;
            for (const job of jobs) {
                if (!TERMINAL_JOB_STATUSES.has(job.status)) {
                    active = true;
                    inFlight.push(job);
                    continue;
                }
                const notificationKey = jobNotificationKey(job);
                if (!job.jobId || seen.has(notificationKey)) {
                    continue;
                }
                // Mark seen first so an unannounced-but-stale finish (below) is
                // never re-evaluated, and a completion is only ever shown once.
                seen.add(notificationKey);
                changed = true;
                const finishedAt = job.updatedAt ? Date.parse(job.updatedAt) : NaN;
                const isRecent = !Number.isFinite(finishedAt)
                    || (Date.now() - finishedAt) <= JOB_NOTIFY_WINDOW_MS;
                if (!isRecent) {
                    continue;
                }
                if (job.kind !== 'preview' && job.status !== 'failed') {
                    finishedServerWork = true;
                }
                if (job.kind === 'index_build' && job.status === 'done') finishedIndexWork = true;
                if (job.kind === 'bulk_mutation' && job.status !== 'failed') {
                    bulkMutationFinished = true;
                }
                const detail = job.message || (job.status === 'failed' ? 'Something went wrong.' : '');
                if (CLUSTERING_JOB_KINDS.has(job.kind)) {
                    // Bulk actions (a big upload, approving several merge
                    // suggestions, a library-wide re-embed sweep) can finish many
                    // of these over time, closely spaced or trickling in one at a
                    // time; buffer and coalesce into one bell entry + toast
                    // instead of one per job (see scheduleClusterFlush/
                    // CLUSTER_FLUSH_QUIET_MS above). Skip intermediate batches
                    // (marked suppressNotification) — only notify on the final one.
                    if (!job.suppressNotification) {
                        pendingClusterCompletionsRef.current.push({
                            title: job.title,
                            detail,
                            failed: job.status === 'failed',
                        });
                        scheduleClusterFlush();
                    }
                } else if (job.kind !== 'preview' && job.kind !== 'ipwork') {
                    // ipwork (backend/both processing mode) runs one job per photo --
                    // same "frequent, low-signal" shape as preview, and the gallery
                    // tile's own processing badge already covers per-photo feedback.
                    const group = indexNotificationGroup(job);
                    // Jobs arrive newest first. An older dedup/idle pass must
                    // not replace the newer completion for the same index.
                    if (group) {
                        const timestamp = Number.isFinite(finishedAt) ? finishedAt : Date.now();
                        if (timestamp <= (indexNotificationTimesRef.current.get(group) ?? -Infinity)) continue;
                        indexNotificationTimesRef.current.set(group, timestamp);
                    }
                    addNotification(job.title, detail, undefined, group);
                    if (TOASTABLE_JOB_KINDS.has(job.kind)) {
                        showToast(detail ? `${job.title} — ${detail}` : job.title, {
                            variant: job.status === 'failed' ? 'error' : 'default',
                            dedupeKey: `job:${job.jobId}`,
                            panel: false,
                        });
                    }
                }
            }
            if (changed) {
                persistSeenJobIds(seen);
            }
            if (finishedServerWork) {
                scheduleDataRefresh(finishedIndexWork ? 0 : 3000);
            }
            if (bulkMutationFinished) {
                publishLibraryChange('bulk-mutation-complete', ['photos', 'people', 'albums', 'explore', 'trash']);
            }
            const ipworkInFlightNow = inFlight.some((job) => job.kind === 'ipwork');
            if (ipworkInFlightNow) {
                // Real activity -- cancel any debounced "finished" finalize so it
                // doesn't fire out from under this notification (mirrors
                // browserProcessingFinalizeTimerRef's handling above).
                if (ipworkProcessingFinalizeTimerRef.current !== null) {
                    window.clearTimeout(ipworkProcessingFinalizeTimerRef.current);
                    ipworkProcessingFinalizeTimerRef.current = null;
                }
                if (!ipworkProcessingNotificationIdRef.current) {
                    ipworkProcessingNotificationIdRef.current = addNotification(
                        'Server processing started',
                        'Photos are being processed on the server.',
                    );
                }
            } else if (ipworkProcessingNotificationIdRef.current && ipworkProcessingFinalizeTimerRef.current === null) {
                const notificationId = ipworkProcessingNotificationIdRef.current;
                ipworkProcessingFinalizeTimerRef.current = window.setTimeout(() => {
                    ipworkProcessingFinalizeTimerRef.current = null;
                    updateNotification(notificationId, {
                        title: 'Server photo processing finished',
                        details: 'Photo-processing activity has gone idle. Index updates and people grouping are reported separately.',
                    });
                    // The library indexes are rebuilt right after processing: refresh now, and once more
                    // shortly after (the index-build job may finish after this poller has gone idle).
                    scheduleDataRefresh();
                    window.setTimeout(() => scheduleDataRefresh(), 45000);
                    if (ipworkProcessingNotificationIdRef.current === notificationId) {
                        ipworkProcessingNotificationIdRef.current = null;
                    }
                }, IPWORK_PROCESSING_FINALIZE_QUIET_MS);
            }
            ipworkJobsInFlightRef.current = ipworkInFlightNow;
            // Publish the in-flight set so the People page + global pill can show
            // that clustering is running. Terminal jobs are excluded, so this
            // empties (hiding the indicator) on the poll that observes completion.
            // Only replace when the id+status signature changed, so an idle poll
            // (or an unchanged in-flight set) doesn't fan a re-render app-wide.
            setActiveJobs((prev) => {
                const signature = (list: JobStatusRecord[]) => list.map((job) => `${job.jobId}:${job.status}`).join('|');
                return signature(prev) === signature(inFlight) ? prev : inFlight;
            });
            if (!active && hasPendingEdits()) scheduleDataRefresh(0);
            jobPollHadActiveRef.current = active;
            return active || hasPendingEdits() || Date.now() < jobPollRequestedUntilRef.current;
        } catch {
            // A transient status failure must not require a window refocus
            // before we can observe a running job's eventual completion.
            return jobPollHadActiveRef.current || hasPendingEdits() || Date.now() < jobPollRequestedUntilRef.current;
        } finally {
            jobPollInFlightRef.current = false;
        }
    }, [addNotification, updateNotification, scheduleClusterFlush, scheduleDataRefresh]);

    const stopJobPolling = useCallback(() => {
        if (jobPollTimerRef.current !== null) {
            window.clearInterval(jobPollTimerRef.current);
            jobPollTimerRef.current = null;
        }
    }, []);

    const startJobPolling = useCallback(() => {
        if (!toolsPageMountedRef.current || !isLikelyAuthenticated()) {
            return;
        }
        // Already polling, or another caller is mid-startup (between kicking off
        // the first poll and this callback deciding whether to arm the interval)
        // — let that one finish setting up jobPollTimerRef instead of racing it.
        if (jobPollTimerRef.current !== null || jobPollStartingRef.current) {
            return;
        }
        jobPollStartingRef.current = true;
        // Poll immediately, then keep polling while jobs remain in flight and go
        // idle once none are left (a nudge or refocus restarts the loop).
        void pollJobStatusesOnce().then((active) => {
            if (!active || !toolsPageMountedRef.current) {
                stopJobPolling();
                return;
            }
            if (jobPollTimerRef.current !== null) {
                return;
            }
            const startedAt = Date.now();
            jobPollTimerRef.current = window.setInterval(() => {
                if (Date.now() - startedAt > JOB_POLL_MAX_MS) {
                    stopJobPolling();
                    return;
                }
                void pollJobStatusesOnce().then((stillActive) => {
                    if (!stillActive) {
                        stopJobPolling();
                    }
                });
            }, JOB_POLL_INTERVAL_MS);
        }).finally(() => {
            jobPollStartingRef.current = false;
        });
    }, [pollJobStatusesOnce, stopJobPolling]);

    // Only the mounted Tools page may wake the indexer for job status. Focus,
    // uploads and mutation nudges elsewhere must not keep its replica alive.
    const registerToolsPageJobPolling = useCallback(() => {
        toolsPageMountedRef.current = true;
        startJobPolling();
        return () => {
            toolsPageMountedRef.current = false;
            stopJobPolling();
            jobPollRequestedUntilRef.current = 0;
            jobPollHadActiveRef.current = false;
            ipworkJobsInFlightRef.current = false;
            setActiveJobs([]);
        };
    }, [startJobPolling, stopJobPolling]);

    useEffect(() => {
        const unsubscribe = onJobPollRequested(() => {
            if (!toolsPageMountedRef.current) return;
            // A mutation can precede visibility of its queued job. Allow a
            // bounded grace period, without polling idle sessions forever.
            jobPollRequestedUntilRef.current = Date.now() + 30000;
            if (jobPollTimerRef.current !== null) void pollJobStatusesOnce();
            startJobPolling();
        });
        const handleVisibility = () => {
            if (document.visibilityState === 'visible') {
                startJobPolling();
            }
        };
        const foregroundReturn = onForegroundReturn(startJobPolling);
        window.addEventListener('focus', startJobPolling);
        document.addEventListener('visibilitychange', handleVisibility);
        // Catch up on anything that finished while the app wasn't open.
        startJobPolling();
        return () => {
            unsubscribe();
            foregroundReturn();
            window.removeEventListener('focus', startJobPolling);
            document.removeEventListener('visibilitychange', handleVisibility);
            stopJobPolling();
            if (clusterFlushTimerRef.current !== null) {
                window.clearTimeout(clusterFlushTimerRef.current);
                clusterFlushTimerRef.current = null;
            }
            if (browserProcessingFinalizeTimerRef.current !== null) {
                window.clearTimeout(browserProcessingFinalizeTimerRef.current);
                browserProcessingFinalizeTimerRef.current = null;
            }
            if (ipworkProcessingFinalizeTimerRef.current !== null) {
                window.clearTimeout(ipworkProcessingFinalizeTimerRef.current);
                ipworkProcessingFinalizeTimerRef.current = null;
            }
        };
    }, [startJobPolling, stopJobPolling, pollJobStatusesOnce]);

    // `pendingRemaining` is a live "not yet processed" count re-queried from the
    // server on every poll -- it shrinks as work completes and can look small at
    // any single instant even while more work keeps trickling in (e.g. uploads
    // still landing). It is NOT the total size of the job, so it must never be
    // used as the notification's totalCount directly (that previously let
    // processedCount race past totalCount, e.g. "Processed 127/102"). The true
    // total-to-date is always processed + failed + whatever's still remaining.
    const ensureBrowserProcessingNotification = useCallback((pendingRemaining: number) => {
        // Real activity is happening (or about to) -- cancel any debounced
        // "finished" finalize from a prior quiet-looking beat so it doesn't fire
        // out from under this notification (see BROWSER_PROCESSING_FINALIZE_QUIET_MS).
        if (browserProcessingFinalizeTimerRef.current !== null) {
            window.clearTimeout(browserProcessingFinalizeTimerRef.current);
            browserProcessingFinalizeTimerRef.current = null;
        }
        const current = browserProcessingNotificationRef.current;
        if (current) {
            current.totalCount = current.processedCount + current.failedCount + pendingRemaining;
            return current;
        }
        // This notification only ever tracks the browser's own claim-and-process
        // loop (see the processingMode/model-availability guards above it never
        // starts under 'backend' mode), so it is always genuinely local work.
        // Under 'both' mode the backend's ipworker is racing to claim and process
        // the same photos server-side at the same time (whichever lands first
        // wins) -- that gets its own standalone notification driven off ipwork
        // job presence (see ipworkProcessingNotificationIdRef in
        // pollJobStatusesOnce) rather than a note folded into this one.
        const next: BrowserProcessingNotificationState = {
            id: addNotification(
                'Processing photos started',
                `Preparing ${pendingRemaining} photo${pendingRemaining === 1 ? '' : 's'} for processing in this browser.`,
                {
                    uploadedCount: 0,
                    totalCount: pendingRemaining,
                    failedCount: 0,
                    skippedDuplicateCount: 0,
                },
            ),
            totalCount: pendingRemaining,
            processedCount: 0,
            failedCount: 0,
            skippedCount: 0,
        };
        browserProcessingNotificationRef.current = next;
        return next;
    }, [addNotification]);

    const syncBrowserProcessingNotification = useCallback((
        state: BrowserProcessingNotificationState,
        status?: string,
        title = 'Processing photos',
    ) => {
        // Skipped (already-done) items required no work but still count against
        // totalCount, so fold them into the displayed "processed" figure -- see
        // BrowserProcessingNotificationState.skippedCount.
        const displayProcessedCount = state.processedCount + state.skippedCount;
        updateNotification(state.id, {
            title,
            details: formatBrowserProcessingNotificationDetails(
                displayProcessedCount,
                state.totalCount,
                state.failedCount,
                status,
            ),
            progress: {
                uploadedCount: displayProcessedCount,
                totalCount: state.totalCount,
                failedCount: state.failedCount,
                skippedDuplicateCount: state.skippedCount,
            },
        });
    }, [updateNotification]);

    const clearNotifications = useCallback(() => {
        notifications.forEach(notification => {
            if (notification.uploadSessionId) void acknowledgeStaleUpload(notification.uploadSessionId).catch(() => undefined);
        });
        setNotifications([]);
    }, [notifications]);

    const markAllNotificationsRead = useCallback(() => {
        notifications.forEach(notification => {
            if (notification.unread && notification.uploadSessionId) {
                void acknowledgeStaleUpload(notification.uploadSessionId).catch(() => undefined);
            }
        });
        setNotifications((prev) => prev.map((notification) => ({ ...notification, unread: false })));
    }, [notifications]);

    const resendInvite = useCallback(async (notificationId: string) => {
        const notification = notifications.find((n) => n.id === notificationId);
        if (!notification?.inviteId) return;
        try {
            await postInviteResend(notification.inviteId);
            updateNotification(notificationId, {
                title: notification.title.replace(/ ends (today|tomorrow)$/, ' sent again'),
                details: 'A new link went out. It works for 72 hours.',
                inviteId: undefined,
            });
        } catch (error) {
            const message = (error as { response?: { data?: { error?: string } } })?.response?.data?.error;
            updateNotification(notificationId, { details: message || 'The invite could not be sent again. Try again in a moment.' });
        }
    }, [notifications, updateNotification]);

    // Shared albums someone opened and invites about to end (backend/routes/activity.py):
    // asked for on start-up and when the person comes back, at most every few minutes.
    useEffect(() => {
        let disposed = false;
        let inFlight = false;
        let lastScope = '';
        let lastAttempt = -Infinity;
        const check = async () => {
            if (disposed || inFlight || !navigator.onLine || !hasForegroundDemand()) return;
            const scope = sessionScope();
            if (scope === lastScope && Date.now() - lastAttempt < ACTIVITY_CHECK_INTERVAL_MS) return;
            inFlight = true;
            try {
                if (!await canAuthenticateRequests() || disposed || sessionScope() !== scope) return;
                lastScope = scope;
                lastAttempt = Date.now();
                const activity = await fetchActivity();
                if (disposed || sessionScope() !== scope || !activity) return;
                const { entries, announced } = activityNotifications(activity, loadAnnouncedActivity(scope));
                saveAnnouncedActivity(scope, announced);
                if (entries.length > 0) {
                    setNotifications((previous) => [
                        ...entries.filter((entry) => !previous.some((n) => n.id === entry.id)),
                        ...previous,
                    ].slice(0, MAX_NOTIFICATION_HISTORY));
                }
            } catch {
                // The next visit asks again.
            } finally {
                inFlight = false;
            }
        };
        const wake = () => { void check(); };
        const visible = () => { if (document.visibilityState === 'visible') wake(); };
        const unsubscribe = onForegroundReturn(wake);
        window.addEventListener('focus', wake);
        window.addEventListener('online', wake);
        document.addEventListener('visibilitychange', visible);
        wake();
        return () => {
            disposed = true;
            unsubscribe();
            window.removeEventListener('focus', wake);
            window.removeEventListener('online', wake);
            document.removeEventListener('visibilitychange', visible);
        };
    }, []);

    // A finished upload's entry gets the server's "All processed in 4 minutes. 9 people found."
    // once the wave it joined completes: asked when the index push reports a finished wave, or every 2 min
    // while the push is down (10 min safety read while it is up), for a few hours at most, and picked up again after a reload.
    const pendingProcessing = notifications
        .filter((n) => n.processing)
        .map((n) => [n.id, n.processing!.sessionId, n.processing!.since].join('|'))
        .join(',');
    useEffect(() => {
        if (!pendingProcessing) return undefined;
        let disposed = false;
        let inFlight = false;
        let lastRead = 0;
        const settle = (id: string, details?: string) => setNotifications((previous) => previous.map((n) => {
            if (n.id !== id) return n;
            const restore = n.processing?.restore;
            const next = { ...n, processing: undefined, ...(restore ? restore : {}) };
            return details === undefined ? next : { ...next, details, unread: true, timestamp: Date.now() };
        }));
        const tick = async () => {
            if (disposed || inFlight || document.visibilityState !== 'visible' || !navigator.onLine) return;
            inFlight = true;
            lastRead = Date.now();
            try {
                for (const entry of pendingProcessing.split(',')) {
                    const [id, sessionId, since] = entry.split('|');
                    if (Date.now() - Number(since) > PROCESSING_WATCH_MS) {
                        settle(id);
                        continue;
                    }
                    try {
                        const summary = await fetchProcessingSummary(sessionId);
                        if (disposed) return;
                        if (summary?.done && !summary.cancelled) {
                            settle(id, processingSummaryText(summary));
                        } else if (summary?.done) {
                            settle(id);
                        }
                    } catch (error) {
                        const status = (error as { response?: { status?: number } })?.response?.status;
                        // Not a wave upload (or no longer known): nothing more to say.
                        if (status === 400 || status === 404) settle(id);
                    }
                }
            } finally {
                inFlight = false;
            }
        };
        const visible = () => { if (document.visibilityState === 'visible') void tick(); };
        const timer = window.setInterval(() => {
            if (indexPushLiveRef.current && Date.now() - lastRead < PROCESSING_PUSH_SAFETY_POLL_MS) return;
            void tick();
        }, PROCESSING_POLL_MS);
        document.addEventListener('visibilitychange', visible);
        // A push (or the socket coming up, which may have missed one) reads the summary once.
        processingNudgeRef.current = () => { void tick(); };
        void tick();
        return () => {
            disposed = true;
            processingNudgeRef.current = null;
            window.clearInterval(timer);
            document.removeEventListener('visibilitychange', visible);
        };
    }, [pendingProcessing, updateNotification]);

    useEffect(() => {
        let disposed = false;
        let inFlight = false;
        let timer: number | undefined;
        let lastScope = '';
        let lastAttempt = -Infinity;
        let retries = 0;
        const check = async (continuation = false) => {
            if (disposed || inFlight || !navigator.onLine || !hasForegroundDemand()) return;
            const scope = sessionScope();
            if (!continuation && scope === lastScope && Date.now() - lastAttempt < 60000) return;
            inFlight = true;
            try {
                if (!await canAuthenticateRequests() || disposed || sessionScope() !== scope) return;
                lastScope = scope;
                lastAttempt = Date.now();
                if (!continuation) retries = 0;
                const response = await reconcileUploadSessions();
                if (disposed || sessionScope() !== scope) return;
                for (const notice of response?.notifications || []) {
                    observeExpiredWaveSession(notice.sessionId);
                    const id = `stale-upload:${scope}:${notice.sessionId}`;
                    setNotifications(previous => previous.some(item => item.id === id) ? previous : [{
                        id, uploadSessionId: notice.sessionId,
                        title: 'Upload was terminated incorrectly, starting processing of uploaded photos now.',
                        details: notice.affectedCount > 0
                            ? `${notice.affectedCount} files did not finish. Completed photos are saved. Retry unfinished files if they are still available on this device.`
                            : 'Completed photos are saved.',
                        timestamp: notice.closedAt * 1000, unread: true,
                    }, ...previous].slice(0, MAX_NOTIFICATION_HISTORY));
                }
                // Only outstanding cleanup gets bounded follow-up calls while
                // a person is using the page. Healthy sessions create no timer.
                if (response?.pending && retries++ < 10) {
                    window.clearTimeout(timer);
                    timer = window.setTimeout(() => { void check(true); }, 30000);
                }
            } catch {
                // Keep durable notices and checkpoints on the server/device;
                // the next foreground visit can retry a failed reconciliation.
            } finally {
                inFlight = false;
            }
        };
        const wake = () => { void check(); };
        const visible = () => { if (document.visibilityState === 'visible') wake(); };
        const unsubscribe = onForegroundReturn(wake);
        window.addEventListener('online', wake);
        window.addEventListener('focus', wake);
        window.addEventListener('pointerdown', wake, { passive: true });
        window.addEventListener('keydown', wake);
        document.addEventListener('visibilitychange', visible);
        wake();
        return () => {
            disposed = true;
            window.clearTimeout(timer);
            unsubscribe();
            window.removeEventListener('online', wake);
            window.removeEventListener('focus', wake);
            window.removeEventListener('pointerdown', wake);
            window.removeEventListener('keydown', wake);
            document.removeEventListener('visibilitychange', visible);
        };
    }, []);

    const unreadCount = notifications.filter((notification) => notification.unread).length;

    const pendingUploadSummary = useMemo(() => {
        if (!pendingUploadSession) {
            return null;
        }
        const unfinished = pendingUploadSession.files.filter((file) => file.status !== 'done');
        const failed = unfinished.filter((file) => file.status === 'failed');
        return {
            fileCount: unfinished.length,
            failedCount: failed.length,
        };
    }, [pendingUploadSession]);

    const pendingUploadFailedFiles = useMemo(() => (
        pendingUploadSession
            ? pendingUploadSession.files.filter((file) => file.status === 'failed')
            : []
    ), [pendingUploadSession]);

    // uploadErrorHandlerRef is only ever wired up by PhotoGallery.tsx's own
    // mount effect -- it's a no-op with the message silently discarded on any
    // other route (Tools, Library, Albums...), even though the global Upload
    // button in the header (RootServiceActions) is reachable from all of
    // them. A toast is route-independent, so it's the fallback that actually
    // guarantees an upload failure is visible instead of vanishing when the
    // user isn't on the Gallery page at that moment.
    const setUploadError = useCallback((message: string | null) => {
        uploadErrorHandlerRef.current?.(message);
        if (message) {
            showToast(message, { variant: 'error' });
        }
    }, []);

    const invalidatePhotoCache = useCallback(() => {
        try {
            // Boot caches are scoped per library (`${base}.${libraryId}`); clear
            // the base key and every per-library variant so none lingers stale.
            for (let i = localStorage.length - 1; i >= 0; i -= 1) {
                const key = localStorage.key(i);
                if (key && (key === PHOTO_CACHE_STORAGE_KEY || key.startsWith(`${PHOTO_CACHE_STORAGE_KEY}.`))) {
                    localStorage.removeItem(key);
                }
            }
        } catch {
            // Cache invalidation should not block upload completion.
        }
    }, []);

    const notifyUploadComplete = useCallback(() => {
        invalidatePhotoCache();
        // Index readiness is separate from upload finalization. Let the server
        // coalesce builds, and nudge polling again once a slow enqueue returns.
        void postTools('/api/tools/indexes/build', {
            scope: 'light',
            reason: 'upload-complete',
            wait: false,
        }).then(() => {
            requestJobPoll();
        }).catch(() => null);
        // Finalizing a photo with faces enqueues a clustering job server-side;
        // wake the job poller so the "Grouping people…" indicator can appear.
        requestJobPoll();
        publishLibraryChange('upload-complete', ['photos', 'albums', 'people', 'explore']);
        const handlers = Array.from(uploadCompletionHandlersRef.current);
        handlers.forEach((handler) => {
            void Promise.resolve().then(handler).catch(() => undefined);
        });
    }, [invalidatePhotoCache]);

    const registerUploadCompletionHandler = useCallback((handler: () => void | Promise<void>) => {
        uploadCompletionHandlersRef.current.add(handler);
        return () => {
            uploadCompletionHandlersRef.current.delete(handler);
        };
    }, []);

    const registerDataRefreshHandler = useCallback((handler: () => void | Promise<void>) => {
        dataRefreshHandlersRef.current.add(handler);
        return () => {
            dataRefreshHandlersRef.current.delete(handler);
        };
    }, []);


    const registerUploadErrorHandler = useCallback((handler: (message: string | null) => void) => {
        uploadErrorHandlerRef.current = handler;
        return () => {
            if (uploadErrorHandlerRef.current === handler) {
                uploadErrorHandlerRef.current = null;
            }
        };
    }, []);

    const loadPersistedSession = useCallback((): PersistedUploadSession | null => {
        if (uploadSessionRef.current) return uploadSessionRef.current;
        try {
            const raw = localStorage.getItem(UPLOAD_SESSION_STORAGE_KEY);
            if (!raw) {
                return null;
            }
            const parsed = JSON.parse(raw) as PersistedUploadSession;
            if (!parsed || !Array.isArray(parsed.files)) {
                return null;
            }
            return parsed;
        } catch {
            return null;
        }
    }, []);

    const persistSession = useCallback((session: PersistedUploadSession | null) => {
        if (session && discardedUploadSessionIdsRef.current.has(session.id)) {
            return;
        }
        const store = uploadSessionStoreRef.current!;
        store.set(session);
        uploadSessionRef.current = store.current;
    }, []);

    const updatePersistedFile = useCallback((fileKey: string, updates: Partial<PersistedUploadFile>) => {
        const current = uploadSessionRef.current;
        if (!current || discardedUploadSessionIdsRef.current.has(current.id)) {
            return;
        }
        uploadSessionStoreRef.current!.update(fileKey, updates);
    }, []);

    // Drops a settled file's checkpoint entry entirely rather than merely
    // trimming it -- nothing ever reads a `done` file's record again (every
    // consumer only filters `done` files out), so this keeps a large wave's
    // checkpoint bounded by its in-flight/failed working set instead of its
    // total size. Call only after every updatePersistedFile write for this
    // file has already happened; a later update() against a removed key is a
    // silent no-op (see UploadSessionStore.update's index guard).
    const removePersistedFile = useCallback((fileKey: string) => {
        const current = uploadSessionRef.current;
        if (!current || discardedUploadSessionIdsRef.current.has(current.id)) {
            return;
        }
        uploadSessionStoreRef.current!.remove(fileKey);
    }, []);

    const releaseCachedUploadFile = useCallback(async (fileKey: string) => {
        uploadSourceFilesRef.current.delete(fileKey);
        uploadPrecomputedHashesRef.current.delete(fileKey);
        if (await uploadSessionStoreRef.current!.checkpoint()) {
            await idbDelete(fileKey);
        }
    }, []);

    useEffect(() => {
        const store = uploadSessionStoreRef.current!;
        const flush = () => { store.flush(); };
        const onVisibilityChange = () => {
            if (document.visibilityState === 'hidden') flush();
        };
        window.addEventListener('pagehide', flush);
        window.addEventListener('beforeunload', flush);
        document.addEventListener('visibilitychange', onVisibilityChange);
        return () => {
            window.removeEventListener('pagehide', flush);
            window.removeEventListener('beforeunload', flush);
            document.removeEventListener('visibilitychange', onVisibilityChange);
            flush();
        };
    }, []);

    const clearPersistedSession = useCallback(async () => {
        const current = uploadSessionRef.current;
        if (current) {
            await Promise.all(current.files.map((file) => idbDelete(file.key).catch(() => undefined)));
        }
        persistSession(null);
        clearUploadRetryAttempts(localStorage);
        // Backstop for blobs the per-file deletes above missed (e.g. finished
        // files already dropped from the session record). Mobile tabs are
        // rarely reloaded, so the load-time sweep alone isn't enough there.
        const liveId = uploadSessionRef.current?.id;
        void idbSweepOrphans((key) => !!liveId && key.startsWith(`${liveId}:`)).catch(() => undefined);
    }, [persistSession]);

    const computeSha256 = async (file: File, signal?: AbortSignal): Promise<string> => {
        // Small files take a single read with no abort hook of their own, so a
        // cancelled upload must be caught before and after it.
        signal?.throwIfAborted();
        if (file.size > LARGE_FILE_HASH_THRESHOLD) return hashLargeFile(file, signal);
        const buffer = await readBlobArrayBuffer(file);
        signal?.throwIfAborted();
        return sha256ArrayBuffer(buffer);
    };

    // Best-effort prefetch of the library's dedup snapshot so uploadFileInChunks
    // can skip a known duplicate before staging a single byte. Until the
    // download arrives, files can miss the early-skip optimization -- the
    // backend's own point-lookup at finalize time stays authoritative, so
    // correctness never depends on this succeeding.
    const fetchKnownHashes = (force = false): Promise<number> => {
        if (libraryHashFetchRef.current) return libraryHashFetchRef.current.promise;
        if (!force && libraryHashFetchedAtRef.current !== null
            && Date.now() - libraryHashFetchedAtRef.current < 60000) {
            return Promise.resolve(libraryHashesRef.current.size);
        }
        const generation = ++libraryHashFetchGenerationRef.current;
        const controller = new AbortController();
        libraryHashesRef.current = new Map();
        libraryHashFetchedAtRef.current = null;
        const request = {
            controller,
            promise: fetchKnownUploadHashes(controller.signal).then((hashes) => {
                if (generation !== libraryHashFetchGenerationRef.current) return 0;
                libraryHashesRef.current = new Map(Object.entries(hashes));
                if (libraryHashesRef.current.size > 0) libraryHashFetchedAtRef.current = Date.now();
                return libraryHashesRef.current.size;
            }).finally(() => {
                if (libraryHashFetchRef.current === request) libraryHashFetchRef.current = null;
            }),
        };
        libraryHashFetchRef.current = request;
        return request.promise;
    };

    // knownHashesRef is grown but never cleared (see its declaration), so a
    // deleted photo's hash lingers after removal -- re-selecting the same
    // file later in the same tab session would be skipped as a "known
    // duplicate" even though the backend has no record of it anymore. Called
    // by delete flows (e.g. PhotoGallery's handleDeletePhotos) with the
    // filenames actually confirmed deleted.
    const releaseKnownHashesForFilenames = useCallback((filenames: string[]): void => {
        if (filenames.length === 0) {
            return;
        }
        // A response sent before this deletion must not reintroduce its hashes.
        libraryHashFetchGenerationRef.current += 1;
        libraryHashFetchRef.current?.controller.abort();
        libraryHashFetchRef.current = null;
        libraryHashFetchedAtRef.current = null;
        pickerHashPrefetchRef.current = null;
        const deleted = new Set(filenames);
        knownHashesRef.current.forEach((filename, hash) => {
            if (deleted.has(filename)) {
                knownHashesRef.current.delete(hash);
            }
        });
        libraryHashesRef.current.forEach((filename, hash) => {
            if (deleted.has(filename)) libraryHashesRef.current.delete(hash);
        });
    }, []);

    // Shared by /upload/init and /upload/finalize: with the backend allowed to
    // scale to zero during a long-running upload (see the keepalive gate below),
    // either call can land on a cold replica and get a 502/503 while it starts.
    // Same exponential backoff (capped 15s, MAX_FINALIZE_RETRIES attempts -- up
    // to ~75s total) for both, since a cold start is a cold start either way.
    const postUploadWithRetry = async (url: string, payload: any, signal?: AbortSignal) => {
        const stopSignal=signal || uploadRetryStopRef.current.signal;
        let lastError: unknown = null;
        for (let attempt = 0; attempt < MAX_FINALIZE_RETRIES; attempt += 1) {
            if (uploadStopRequestedRef.current || signal?.aborted) {
                throw new Error(UPLOAD_STOPPED_ERROR);
            }
            try {
                return await postUpload(url, payload);
            } catch (err) {
                lastError = err;
                if (!isRetriableUploadError(err)) {
                    break;
                }
                await waitForUploadRetry(Math.min(1000 * Math.pow(2, attempt), 15000),stopSignal);
            }
        }
        throw lastError || new Error(`Request to ${url} failed.`);
    };
    const postInitWithRetry = (payload: any, signal?: AbortSignal) => postUploadWithRetry('/upload/init', payload, signal);

    // Same retry/backoff schedule as postUploadWithRetry above, but for calls
    // that run through the shared uploadDispatchGateRef (capacity
    // UPLOAD_DISPATCH_CONCURRENCY -- see flushInitBatch/flushFinalizeBatch
    // and UPLOAD_DISPATCH_CONCURRENCY's own comment for the capacity-2 ->
    // uncapped -> capacity-8 -> shared-across-all-three-phases history). Each
    // retry attempt gets its own gate.run() job rather than one job that
    // sleeps through the whole backoff, so a retriable-failing request never
    // holds a slot idle across its backoff sleep -- this is what makes a
    // bounded cap safe again after 05f43ee: a slot releases the instant an
    // attempt settles instead of being monopolized by a stragglers's backoff.
    const runGatedRequestWithRetry = (
        gate: ReturnType<typeof createDispatchGate>,
        url: string,
        payload: any,
    ): Promise<any> => new Promise((resolve, reject) => {
        const signal=uploadRetryStopRef.current.signal;
        let inFlight=false;
        let settled=false;
        const finish=(error: unknown, result?: any) => {
            if (settled) return;
            settled=true;
            signal.removeEventListener('abort',onStop);
            if (error) reject(error); else resolve(result);
        };
        // Let an in-flight finalize return its durable result. Waiting work
        // and retries can stop immediately without losing that confirmation.
        const onStop=() => { if (!inFlight) finish(new Error(UPLOAD_STOPPED_ERROR)); };
        signal.addEventListener('abort',onStop,{once:true});
        const attemptOnce = (attempt: number) => {
            gate.run(async () => {
                if (settled || signal.aborted || uploadStopRequestedRef.current) {
                    finish(new Error(UPLOAD_STOPPED_ERROR));
                    return;
                }
                inFlight=true;
                const startedAt=Date.now();
                try {
                    finish(null,await postUpload(url, payload));
                } catch (err) {
                    inFlight=false;
                    if (signal.aborted || uploadStopRequestedRef.current) {
                        finish(new Error(UPLOAD_STOPPED_ERROR));
                        return;
                    }
                    // The transport logs every request as attempt 0; this is
                    // the retry history of one batch, so a file's path to
                    // "failed" can be reconstructed from the logs.
                    const status=(err as {status?: number; response?: {status?: number}})?.status
                        ?? (err as {response?: {status?: number}})?.response?.status;
                    perf.recordSpan('upload.gated_request.failed', Date.now()-startedAt, {
                        path: url, attempt, status: status ?? 0, files: Array.isArray(payload?.files) ? payload.files.length : 1,
                        final: attempt >= MAX_FINALIZE_RETRIES - 1 || !isRetriableUploadError(err),
                    });
                    if (attempt >= MAX_FINALIZE_RETRIES - 1 || !isRetriableUploadError(err)) {
                        finish(err);
                        return;
                    }
                    const delay = Math.min(1000 * Math.pow(2, attempt), 15000);
                    void (async () => {
                        try {
                            await waitForUploadRetry(delay,signal);
                            attemptOnce(attempt + 1);
                        } catch (error) { finish(error); }
                    })();
                }
            });
        };
        attemptOnce(0);
    });

    // Purely caps how many /upload/client-processing calls run at once via
    // the shared uploadDispatchGateRef -- deliberately NOT
    // runGatedRequestWithRetry: that helper also adds retry/backoff and
    // checks uploadStopRequestedRef, which governs the raw blob-transfer
    // phase, not background AI-processing reporting (callers here already
    // own their own cancellation via browserProcessingCancelRef and their
    // own error handling/retry policy). This wrapper changes only
    // concurrency; every other behavior (errors, resolution) is identical
    // to calling postUpload directly.
    const postClientProcessingGated = (payload: any): Promise<any> => new Promise((resolve, reject) => {
        uploadDispatchGateRef.current.run(async () => {
            try {
                resolve(await postUpload('/upload/client-processing', payload));
            } catch (err) {
                reject(err);
            }
        });
    });

    // 2026-08-30: /upload/processing/claim and /upload/processing/heartbeat
    // were the only upload-path calls never routed through
    // uploadDispatchGateRef -- each browser-processing lane fired its own
    // claim/heartbeat unrestricted, on top of whatever the gate already had
    // in flight. A live HAR capture during the 50GB benchmark run caught the
    // effect directly: claim calls were bimodal, usually under a second but
    // occasionally 4-30s when they landed on an already-saturated replica
    // fighting the same GUNICORN_THREADS pool as gated calls. Routing them
    // through the same gate makes total upload-related concurrency actually
    // bounded by one number again, instead of UPLOAD_DISPATCH_CONCURRENCY
    // plus an unbounded extra stream.
    const runGatedProcessingCall = <T,>(fn: () => Promise<T>): Promise<T> => new Promise((resolve, reject) => {
        uploadDispatchGateRef.current.run(async () => {
            try {
                resolve(await fn());
            } catch (err) {
                reject(err);
            }
        });
    });

    // Fresh (non-resumed) uploads register in chunks via /upload/init-batch
    // instead of one /upload/init HTTP round trip per file -- each of the
    // (up to ~20) concurrent upload lanes calls requestBatchedInit for its own
    // file at roughly the same moment. Resumed uploads (existingUploadId
    // already set) skip this and call postInitWithRetry directly -- see
    // uploadFileInChunks.
    //
    // Debounced with a hard cap, not a single fixed window: each lane only
    // reaches this call after its own file finishes hashing (crypto.subtle),
    // and hash time scales with file size -- a batch of files with varied
    // sizes arrives staggered, not all at once. A single short fixed window
    // (previously 30ms) closed before slower lanes' hashes finished, so most
    // batches ended up size 1 in practice (confirmed live: every batch in a
    // production HAR capture had exactly 1 file). Instead, every new arrival
    // resets a short debounce (catches lanes finishing within a few ms of
    // each other); a longer max-wait timer from the FIRST arrival guarantees
    // the batch still flushes promptly even if requests keep trickling in
    // one at a time rather than clustering.
    //
    // flushInitBatch takes a `force` flag: debounce/max-wait firings pass
    // force=false (only send if a slot's free, otherwise leave the batch
    // open and retry the instant one frees via gate.onNextFreeSlot -- lets
    // arrivals keep coalescing into a bigger batch while backend is busy
    // instead of dispatching a stream of small ones), while the
    // same-filename guard and the hard size cap below pass force=true (must
    // close now, no matter what).
    // 2026-10-31: raised 12->24 alongside backend's MAX_INIT_BATCH_FILES
    // (20->40, see backend/app.py) now that the upload app has its own
    // isolated capacity -- stays under the backend's enforced per-request cap.
    const INIT_BATCH_MAX_SIZE = 24;
    const INIT_BATCH_DEBOUNCE_MS = 50;
    const INIT_BATCH_MAX_WAIT_MS = 250;
    // Keep manifest admission close to the transfer cursor. Full-selection
    // registration made startup proportional to file count and an unbounded
    // background pass competed with finalization on the same Table rows.
    const WAVE_STARTUP_ADMISSION_SIZE = 48;
    // Refill early enough to outlast a slow registration call. On 2026-11-27
    // /items calls of ~144 files took 2-9 s on average and up to ~20 s while
    // finalizes ran; with 48 files of runway (~12 s at ~4 files/s) the window
    // ran dry and init batches queued behind the call. 144 files is ~36 s.
    const WAVE_ADMISSION_LOW_WATER = 144;
    const WAVE_ADMISSION_HIGH_WATER = 288;

    const flushInitBatch = (force: boolean) => {
        if (batchInitDebounceTimerRef.current) {
            clearTimeout(batchInitDebounceTimerRef.current);
            batchInitDebounceTimerRef.current = null;
        }
        if (batchInitMaxWaitTimerRef.current) {
            clearTimeout(batchInitMaxWaitTimerRef.current);
            batchInitMaxWaitTimerRef.current = null;
        }
        if (pendingBatchInitRef.current.length === 0) {
            return;
        }
        const gate = uploadInitGateRef.current;
        if (!force && !gate.hasFreeSlot()) {
            // Gate is full -- don't snapshot yet. Leave pendingBatchInitRef
            // open so new arrivals keep piling into it, and retry (forced)
            // the instant a slot frees up.
            gate.onNextFreeSlot(() => flushInitBatch(true));
            return;
        }
        const batch = pendingBatchInitRef.current;
        pendingBatchInitRef.current = [];
        // Where an init batch spends its time, one span per stage: waiting to
        // be sent (debounce, or the init gate being full), resolving wave
        // identities, then the request itself (gate slot, retries, round trip).
        const flushedAt = Date.now();
        const oldestQueuedAt = Math.min(...batch.map((req) => req.queuedAt ?? flushedAt));
        perf.recordSpan('upload.init.stage.flush_wait', flushedAt - oldestQueuedAt, { n: batch.length });
        void (async () => {
            // Resolve this batch's wave identities. Live sessions normally
            // registered their full pending manifest before workers started,
            // making this local; missing items are registered here as an
            // idempotent fallback. Group by session in case more than one
            // lands in the same debounce window.
            const admissionByKey = new Map<string, Record<string,string>>();
            if (waveShadowEnabled()) {
                const bySession = new Map<PersistedUploadSession, PersistedUploadFile[]>();
                for (const req of batch) {
                    const files = bySession.get(req.session) || [];
                    files.push(req.fileMeta);
                    bySession.set(req.session, files);
                }
                for (const [session, files] of Array.from(bySession)) {
                    try {
                        const resolved = await registerWaveItemsBatch(session, files);
                        Array.from(resolved).forEach(([key, identity]) => admissionByKey.set(key, identity));
                    } catch (error) {
                        // Live admission failures are fatal for the files they
                        // cover -- reject just this session's batch entries.
                        // Shadow-only (not live) is advisory and best-effort:
                        // swallow the failure and let init proceed without it,
                        // per this describe block's own contract above.
                        if (waveLiveEnabled()) {
                            for (const req of batch) {
                                if (files.includes(req.fileMeta)) req.reject(error);
                            }
                        }
                    }
                }
            }
            const admitted = batch.filter((req) => !waveLiveEnabled() || admissionByKey.has(req.fileMeta.key));
            perf.recordSpan('upload.init.stage.identity', Date.now() - flushedAt, { n: batch.length });
            if (!admitted.length) return;
            const requestStartedAt = Date.now();
            runGatedRequestWithRetry(gate, '/upload/init-batch', {
                files: admitted.map(({ fileMeta, totalSize, sha256 }) => ({ filename: fileMeta.name, totalSize, sha256,
                    ...admissionByKey.get(fileMeta.key),
                    ...(isVideoFilename(fileMeta.name) ? {includeMetadata: true} : getRuntimeConfig().browserUploadPreparation ? {includePreview: true, includeMetadata: true} : {}),
                })),
            })
                .then((response) => {
                    perf.recordSpan('upload.init.stage.request', Date.now() - requestStartedAt, { n: admitted.length });
                    const results = Array.isArray(response?.results) ? response.results : [];
                    admitted.forEach((req, index) => {
                        const result = results[index];
                        if (result && !result.error) {
                            req.resolve(result);
                        } else {
                            req.reject(Object.assign(new Error(result?.error || 'Batch init failed for this file.'), { code: result?.code }));
                        }
                    });
                })
                .catch((err) => {
                    admitted.forEach((req) => req.reject(err));
                });
        })();
    };

    const requestBatchedInit = (fileMeta: PersistedUploadFile, session: PersistedUploadSession, totalSize: number, sha256: string): Promise<any> => (
        new Promise((resolve, reject) => {
            // Never let two entries for the identical filename land in the same
            // /upload/init-batch request -- the backend reserves blob names keyed
            // purely by filename per request, so two same-named files in one call
            // corrupt each other's reservation (both can end up staging blocks to
            // the same blob). This happens more than it sounds: Apple Photos
            // exports many distinct edited photos all as "FullSizeRender.heic",
            // and a folder-select can easily land two of them in the same debounce
            // window. Flushing the in-flight batch first guarantees the duplicate
            // starts a fresh batch instead.
            if (pendingBatchInitRef.current.some((req) => req.fileMeta.name === fileMeta.name)) {
                flushInitBatch(true);
            }
            // Time from joining the batch to its answer: debounce plus the round trip.
            const queuedAt = Date.now();
            const record = () => perf.recordSpan('upload.lane.wait.init_batch', Date.now() - queuedAt);
            pendingBatchInitRef.current.push({
                fileMeta, session, totalSize, sha256, queuedAt,
                resolve: (value: any) => { record(); resolve(value); },
                reject: (reason: unknown) => { record(); reject(reason); },
            });
            if (pendingBatchInitRef.current.length >= INIT_BATCH_MAX_SIZE) {
                flushInitBatch(true);
                return;
            }
            if (batchInitDebounceTimerRef.current) {
                clearTimeout(batchInitDebounceTimerRef.current);
            }
            batchInitDebounceTimerRef.current = setTimeout(() => { flushInitBatch(false); }, INIT_BATCH_DEBOUNCE_MS);
            if (!batchInitMaxWaitTimerRef.current) {
                batchInitMaxWaitTimerRef.current = setTimeout(() => { flushInitBatch(false); }, INIT_BATCH_MAX_WAIT_MS);
            }
        })
    );

    // /upload/finalize-batch: same reasoning as /upload/init-batch above, for
    // the finalize step instead. Each lane's background finalizeUploadedFile
    // task (see runUploadSession) reaches this call independently, once its
    // own file's blocks are committed. finalize_uploaded_file itself is
    // unchanged server-side; this only cuts how many separate HTTP
    // requests/gunicorn threads are spent invoking it.
    //
    // Collect for a fixed window from the first ready file. The previous
    // resettable 200ms debounce flushed on small gaps between arrivals: a
    // small-file HAR averaged only 2.02 files/request despite the cap of 24.
    // Arrivals neither shorten nor extend this window. Transfers continue
    // independently; an isolated final file flushes promptly when the
    // dispatch gate has capacity. A one-second window improved batch fullness
    // but made the common small upload visibly wait after Blob commit.
    //
    // Same `force` split as flushInitBatch above, same reasoning.
    //
    // Stay below the backend's shared init/finalize request cap. Larger
    // batches still perform sequential per-file work on the server.
    // The window itself comes from finalizeBatchWindow: short while the server
    // is idle, longer while it is busy so each call carries more files.

    const flushFinalizeBatch = (force: boolean) => {
        if (batchFinalizeDebounceTimerRef.current) {
            clearTimeout(batchFinalizeDebounceTimerRef.current);
            batchFinalizeDebounceTimerRef.current = null;
        }
        if (batchFinalizeMaxWaitTimerRef.current) {
            clearTimeout(batchFinalizeMaxWaitTimerRef.current);
            batchFinalizeMaxWaitTimerRef.current = null;
        }
        if (pendingBatchFinalizeRef.current.length === 0) {
            return;
        }
        const gate = uploadDispatchGateRef.current;
        if (!force && !gate.hasFreeSlot()) {
            gate.onNextFreeSlot(() => flushFinalizeBatch(true));
            return;
        }
        const batch = pendingBatchFinalizeRef.current;
        pendingBatchFinalizeRef.current = [];
        const callStartedAt = Date.now();
        finalizeInFlightRef.current += 1;
        runGatedRequestWithRetry(gate, '/upload/finalize-batch', {
            files: batch.map(({ filename, uploadId, totalSize, contentType, sha256, clientProcessing, clientProcessingReport, clientAssetId, blobName, clientLastModified, clientMetadata, preparationReport, uploadBatchId, waveSessionId, waveItemId }) => ({
                filename, uploadId, totalSize, contentType, sha256, clientProcessing, clientProcessingReport, clientAssetId, blobName, clientLastModified, clientMetadata, preparationReport, uploadBatchId,
                ...(waveSessionId ? {waveSessionId,waveItemId} : {}),
            })),
        })
            .then((response) => {
                const results = Array.isArray(response?.results) ? response.results : [];
                batch.forEach((req, index) => {
                    const result = results[index];
                    if (result && !result.error) {
                        req.resolve(result);
                    } else {
                        req.reject(new Error(result?.error || 'Batch finalize failed for this file.'));
                    }
                });
            })
            .catch((err) => {
                batch.forEach((req) => req.reject(err));
            })
            .finally(() => {
                finalizeInFlightRef.current = Math.max(0, finalizeInFlightRef.current - 1);
                finalizeLastCallMsRef.current = Date.now() - callStartedAt;
            });
    };

    const requestBatchedFinalize = (payload: {
        filename: string;
        uploadId: string;
        totalSize: number;
        contentType: string;
        sha256: string;
        clientProcessing?: unknown;
        clientProcessingReport?: unknown;
        clientAssetId?: string;
        blobName?: string;
        clientLastModified?: number;
        clientMetadata?: UploadMetadataDescriptor;
        preparationReport?: PreparedUpload['preparationReport'];
        uploadBatchId?: string;
        waveSessionId?: string;
        waveItemId?: string;
    }): Promise<any> => (
        new Promise((resolve, reject) => {
            // Same same-filename guard as requestBatchedInit -- two entries
            // for the identical filename landing in the same finalize-batch
            // request would both try to create/rename the same metadata row
            // in one loop iteration each, immediately after each other.
            if (pendingBatchFinalizeRef.current.some((req) => req.filename === payload.filename)) {
                flushFinalizeBatch(true);
            }
            pendingBatchFinalizeRef.current.push({ ...payload, resolve, reject });
            if (pendingBatchFinalizeRef.current.length >= FINALIZE_BATCH_MAX_SIZE) {
                flushFinalizeBatch(true);
                return;
            }
            const batchWindow = finalizeBatchWindow({ inFlight: finalizeInFlightRef.current, lastCallMs: finalizeLastCallMsRef.current });
            if (!batchFinalizeDebounceTimerRef.current) {
                batchFinalizeDebounceTimerRef.current = setTimeout(() => { flushFinalizeBatch(false); }, batchWindow.collectMs);
            }
            if (!batchFinalizeMaxWaitTimerRef.current) {
                batchFinalizeMaxWaitTimerRef.current = setTimeout(() => { flushFinalizeBatch(false); }, batchWindow.maxWaitMs);
            }
        })
    );

    const startBrowserProcessing = useCallback(async (options: BrowserProcessingStartOptions = {}) => {
        if (browserProcessingStartInFlightRef.current) {
            return 0;
        }
        // Don't pull pending work before the user is authenticated; the request
        // would 401 and the scheduler would log a spurious failure on every tick.
        if (!(await canAuthenticateRequests())) {
            return 0;
        }
        browserProcessingStartInFlightRef.current = true;
        browserProcessingCancelRef.current = false;
        let processedCount = 0;
        let isAutomaticPull = false;
        try {
            const requestedItems = Array.isArray(options.items) && options.items.length > 0
                ? Array.from(new Map(options.items
                    .map((item) => ({
                        filename: String(item?.filename || '').trim(),
                        rotation: normalizeRotationDegrees(item?.rotation || 0),
                    }))
                    .filter((item) => Boolean(item.filename))
                    .map((item) => [item.filename, item] as const)).values())
                : Array.isArray(options.filenames)
                    ? Array.from(new Map(options.filenames
                        .map((filename) => String(filename || '').trim())
                        .filter(Boolean)
                        .map((filename) => [filename, { filename, rotation: 0 }] as const)).values())
                    : [];
            const requestedFilenames = requestedItems.map((item) => item.filename);
            const requestedSteps = buildRequestedBrowserProcessingSteps(options.actions);
            isAutomaticPull = requestedFilenames.length === 0;
            // Turbo processes several photos at once; pull enough pending work to
            // keep every concurrent slot fed. Off (concurrency 1) preserves the
            // original one-at-a-time drain exactly.
            const concurrency = getBrowserProcessingConcurrency();
            // Fetch a decent-sized batch up front, independent of lane count --
            // otherwise a low concurrency (e.g. 1-2 lanes, the common case with
            // turbo off) means re-polling /upload/processing/pending after almost
            // every photo. A bigger batch also gives each lane's persistent AI
            // worker (see runDrainWorker below) more photos to stay warm across
            // before the batch drains and it has to fetch again.
            const pendingBatchSize = Math.max(concurrency, PENDING_PROCESSING_BATCH_SIZE);
            // Defer the automatic background pull while an upload session is
            // actively transferring files: running CPU-heavy detection/embedding
            // work (WASM) concurrently with in-flight uploads was making the app
            // sluggish. runUploadSession explicitly recomputes keep-alive state
            // once it finishes, so nothing is lost -- this just sequences the two
            // phases instead of interleaving them. Leave the keep-alive alone
            // here: the upload owns it for the duration of the transfer, and a
            // heartbeat tick landing mid-upload must not release the wake lock.
            // Explicit, user-initiated requests (isAutomaticPull false) still run
            // immediately regardless.
            if (isAutomaticPull && uploadingRef.current) {
                return 0;
            }
            // Backend-only deployments never load browser AI (see the processingMode
            // guard in loadBrowserAiModel), so browserAiModelStateRef should already
            // never read 'available' here -- this check is a direct, explicit guard
            // against automatically claiming/downloading photos for in-browser work
            // in that mode, rather than relying solely on that indirect side effect.
            if (isAutomaticPull && getRuntimeConfig().processingMode === 'backend') {
                keepAliveRef.current?.stop();
                return 0;
            }
            // Explicit workbench runs can also contain only backend-owned or
            // model-gated steps. Do not create a browser progress notification
            // (or claim leases) when this browser cannot run any of them.
            const initialSteps = restrictStepsForModel(
                restrictStepsForProcessingMode(requestedSteps, getRuntimeConfig().processingMode || 'browser'),
                browserAiModelStateRef.current.status === 'available',
            );
            if (initialSteps && initialSteps.size === 0) {
                return 0;
            }
            // Note: automatic pulls used to also bail out entirely here whenever the
            // AI model wasn't loaded/available, on the theory that it'd just download
            // pending images to run baseline (thumbnail/EXIF/geocode) steps that don't
            // need the model. But loadBrowserAiModel is only ever triggered by an
            // explicit user click (never automatically), so a normal session that
            // never touches that button left preview/exif/geocode stuck at 'pending'
            // forever -- not just OCR/face/vision, which genuinely do need the model.
            // restrictStepsForModel below already limits what a pass claims/runs to
            // baseline-only steps while the model isn't available, so baseline work
            // now proceeds unconditionally; AI-gated steps still wait for the model.
            const pendingResponse = requestedFilenames.length > 0
                ? { pending: requestedItems.map((item) => ({ ...item, statuses: {} })) }
                : await getUpload(`/upload/processing/pending?limit=${pendingBatchSize}`);
            const pending = Array.isArray(pendingResponse?.pending) ? pendingResponse.pending : [];
            if (pending.length === 0) {
                // Queue drained: release the background keep-alive so the tab stops
                // holding a wake lock / heartbeat worker while idle. Any faces that
                // were deferred (a rare genuine throttle/failure) are retried when
                // the tab next becomes visible.
                keepAliveRef.current?.stop();
                return 0;
            }
            // There is work to drain: keep the tab processing at full speed even
            // when it is hidden/minimized, and keep the device from sleeping/
            // locking. Only meaningful once on-device AI is on.
            if (browserAiModelStateRef.current.status === 'available') {
                keepAliveRef.current?.start();
            }
            const pendingTotal = Number(pendingResponse?.totalPending);
            const pendingRemaining = isAutomaticPull && Number.isFinite(pendingTotal)
                ? Math.max(pending.length, pendingTotal)
                : pending.length;
            const browserProcessingNotification = ensureBrowserProcessingNotification(pendingRemaining);
            const processOnePendingItem = async (
                item: any,
                aiWorkerHandle?: BrowserAiWorkerHandle,
                preClaimed?: { claimed?: boolean; leaseId?: string; processingRevision?: string; processingFence?: string; thumbnailUploadUrl?: string; reason?: string },
            ): Promise<void> => {
                if (browserProcessingCancelRef.current) {
                    return;
                }
                const filename = String(item?.filename || '');
                const itemRotation = normalizeRotationDegrees(item?.rotation || 0);
                if (!filename) {
                    return;
                }
                // Only run the steps the current model state / deploy-time processing
                // mode allow. When browser AI isn't loaded, on-device AI steps are
                // dropped and left pending; in 'backend' mode, thumbnail/exif are also
                // dropped (ipworker owns them there). A null result means "all steps"
                // (browser AI available, non-backend mode); an empty set means nothing
                // runnable right now (only gated/owned steps were requested).
                const effectiveSteps = restrictStepsForModel(
                    restrictStepsForProcessingMode(requestedSteps, getRuntimeConfig().processingMode || 'browser'),
                    browserAiModelStateRef.current.status === 'available',
                );
                if (effectiveSteps && effectiveSteps.size === 0) {
                    return;
                }
                if (!options.force) {
                    const statuses = item?.statuses || {};
                    if (!hasRunnableBrowserStep(statuses, effectiveSteps) && requestedFilenames.length === 0) {
                        // All requested steps are already terminal (duplicate/already
                        // processed by the time this batch ran) -- nothing left to do,
                        // so count it as done rather than leaving it stuck at 0/N.
                        browserProcessingNotification.skippedCount += 1;
                        syncBrowserProcessingNotification(browserProcessingNotification);
                        return;
                    }
                }
                let claim: { claimed?: boolean; leaseId?: string; processingRevision?: string; processingFence?: string; thumbnailUploadUrl?: string } | null = null;
                if (preClaimed) {
                    // Already claimed in the batch call runDrainWorker made for this
                    // lane's first item -- skip the redundant per-item network call.
                    claim = preClaimed;
                } else {
                    try {
                        claim = await runGatedProcessingCall(() => postUpload('/upload/processing/claim', {
                            filename,
                            steps: effectiveSteps ? Array.from(effectiveSteps) : undefined,
                        }));
                    } catch (err) {
                        if (shouldSuppressLeaseWarning(err)) {
                            return;
                        }
                        throw err;
                    }
                }
                if (!claim?.claimed) {
                    return;
                }
                const processingStartedAt = performance.now();
                // /upload/client-processing already clears the lease server-side once
                // it succeeds (apply_client_processing_results_for_file) -- so once
                // that call has gone through, the explicit /release below in `finally`
                // has nothing left to do. Skip it then and save the round trip; only
                // fall back to it when no report was ever sent (e.g. every requested
                // step was already terminal before this attempt started).
                let leaseReleasedByReport = false;
                try {
                    syncBrowserProcessingNotification(browserProcessingNotification, `Processing ${filename}`);
                    let imageUrl = String(item?.sourceUrl || '');
                    if (!imageUrl) {
                        const access = await get(`/api/photos/access/image/${encodeURIComponent(filename)}`);
                        imageUrl = String(access?.url || '');
                    }
                    if (!imageUrl) {
                        throw new Error('Image access URL was not returned.');
                    }
                    const blob = await fetchProcessingBlob(imageUrl);
                    const file = new File([blob], filename, { type: blob.type || 'application/octet-stream' });
                    // Skip the one guaranteed-to-fail attempt right after this
                    // tab's own upload finalized this file (see
                    // freshlyUploadedFilenamesRef's comment) -- any later pass
                    // for the same filename (stale-version requeue, manual
                    // repair) tries the backend preview normally.
                    const wasFreshlyUploaded = freshlyUploadedFilenamesRef.current.delete(filename);
                    // See shouldSkipConvertedRawPreview: confirmed live making Tools > Force
                    // re-run a permanent no-op for RAW files (IMG_9206.DNG/IMG_9209.DNG, 2026-09-15).
                    const skipConvertedPreview = wasFreshlyUploaded
                        || shouldSkipConvertedRawPreview(Boolean(options.force), effectiveSteps);
                    const convertedPreview = skipConvertedPreview ? undefined : await fetchConvertedRawPreview(filename);
                    await runGatedProcessingCall(() => postUpload('/upload/processing/heartbeat', { filename, leaseId: claim?.leaseId || '', processingFence: claim?.processingFence })).catch(() => undefined);
                    const result = await runBrowserProcessing(
                        file,
                        `browser-${filename}`,
                        performance.now(),
                        browserAiModelStateRef.current as Parameters<BrowserProcessingRuntime['runBrowserProcessing']>[3],
                        {
                            clientProcessing: {},
                            clientProcessingReport: [],
                        },
                        {
                            faceRotationDegrees: itemRotation,
                            thumbnailRotationDegrees: itemRotation,
                            convertedPreview,
                            aiWorkerHandle,
                            requestedSteps: effectiveSteps,
                        },
                    );
                    const filteredResult = filterBrowserProcessingResult(result, effectiveSteps);
                    const faceDeferred = effectiveSteps?.has('face') && isDeferrableFaceResult(filteredResult);
                    let thumbnailAlreadyUploaded = false;
                    if (filteredResult?.clientProcessing?.thumbnail) {
                        try {
                            thumbnailAlreadyUploaded = await uploadBrowserThumbnailDirectly(
                                filename,
                                filteredResult,
                                String(claim?.thumbnailUploadUrl || item?.thumbnailUploadUrl || ''),
                            );
                        } catch (thumbnailErr) {
                            console.warn(`Direct thumbnail upload failed for ${filename}.`, thumbnailErr);
                            delete filteredResult.clientProcessing.thumbnail;
                            filteredResult.clientProcessingReport = [
                                ...(Array.isArray(filteredResult.clientProcessingReport) ? filteredResult.clientProcessingReport : []),
                                {
                                    clientAssetId: `browser-${filename}`,
                                    step: 'thumbnail',
                                    status: 'failed',
                                    reason: 'direct_thumbnail_upload_failed',
                                    durationMs: Math.max(0, Math.round(performance.now() - processingStartedAt)),
                                    runtime: 'browser-processing-scheduler',
                                },
                            ];
                        }
                    }
                    await postClientProcessingGated({
                        filename,
                        processingRevision: claim?.processingRevision, processingFence: claim?.processingFence, leaseId: claim?.leaseId,
                        clientProcessingSchemaVersion: CLIENT_PROCESSING_SCHEMA_VERSION,
                        clientProcessing: filteredResult.clientProcessing,
                        clientProcessingReport: filteredResult.clientProcessingReport,
                        clientAssetId: `browser-${filename}`,
                        uploadId: `browser-${filename}`,
                        thumbnailAlreadyUploaded,
                        // null (no explicit action filter -- the common automatic-pull
                        // case) means this pass covered every step, matching the
                        // backend's default full-sweep assumption when claimedSteps is
                        // omitted; a narrower Tools-page action (e.g. "retry OCR only")
                        // sends its exact scope so other steps aren't touched.
                        ...(effectiveSteps ? { claimedSteps: Array.from(effectiveSteps) } : {}),
                    });
                    leaseReleasedByReport = true;
                    reportBrowserProcessingOutcome(true);
                    if (faceDeferred) {
                        browserProcessingDeferredRef.current.set(filename, itemRotation);
                        syncBrowserProcessingNotification(browserProcessingNotification, `Deferred ${filename} for later face retry`);
                        return;
                    }
                    processedCount += 1;
                    browserProcessingNotification.processedCount += 1;
                    syncBrowserProcessingNotification(browserProcessingNotification);
                } catch (err) {
                    const errorName = String((err as Error)?.name || '');
                    const errorMessage = String((err as Error)?.message || '');
                    if (
                        errorName === 'FaceModelDeferredError'
                        || errorMessage.includes('face_model_unavailable')
                        || errorMessage.includes('background_throttled')
                    ) {
                        browserProcessingDeferredRef.current.set(filename, itemRotation);
                        updatePersistedFile(filename, { status: 'pending', error: undefined });
                        syncBrowserProcessingNotification(browserProcessingNotification, `Deferred ${filename} for later face retry`);
                        return;
                    }
                    browserProcessingNotification.failedCount += 1;
                    reportBrowserProcessingOutcome(false);
                    const statuses = item?.statuses || {};
                    const failureReport = buildBrowserProcessingFailureReport(filename, statuses, effectiveSteps, processingStartedAt);
                    if (failureReport.length > 0) {
                        try {
                            await postClientProcessingGated({
                                filename,
                                processingRevision: claim?.processingRevision, processingFence: claim?.processingFence, leaseId: claim?.leaseId,
                                clientProcessingSchemaVersion: CLIENT_PROCESSING_SCHEMA_VERSION,
                                clientProcessing: {},
                                clientProcessingReport: failureReport,
                                clientAssetId: `browser-${filename}`,
                                uploadId: `browser-${filename}`,
                            });
                            leaseReleasedByReport = true;
                        } catch (postErr) {
                            console.warn(`Browser processing failure report was not accepted for ${filename}.`, postErr);
                        }
                    }
                    console.warn(`Browser processing failed for ${filename}.`, err);
                    syncBrowserProcessingNotification(browserProcessingNotification, `Failed ${filename}`);
                } finally {
                    if (!leaseReleasedByReport) {
                        await postUpload('/upload/processing/release', { filename, leaseId: claim?.leaseId || '', processingFence: claim?.processingFence }).catch(() => undefined);
                    }
                }
            };
            // Drain `pending` with up to `concurrency` items in flight at once. Each
            // lane pulls the next index and processes it; with concurrency 1 this is
            // exactly the original serial drain. Items are independent (each holds its
            // own server-side lease), so distinct filenames never collide.
            //
            // Each lane is its own "conveyor belt": one persistent AI worker created
            // once per lane and reused for every photo that lane pulls, instead of a
            // fresh Worker (and a from-scratch CLIP/vocabulary reload) per photo --
            // see createPersistentBrowserAiWorker. Skipped entirely when this batch
            // can't use it anyway (model not loaded, or backend-owns-AI mode), so an
            // idle/ineligible drain never pays for a worker it won't use.
            const shouldUseAiWorker = browserAiModelStateRef.current.status === 'available'
                && (getRuntimeConfig().processingMode || 'browser') !== 'backend';
            const workerCount = Math.max(1, Math.min(concurrency, pending.length));
            // Batch-claim only the first `workerCount` items -- as many as are
            // about to start being worked on right now (every lane begins
            // pulling from index 0 simultaneously via Promise.all below), not
            // the whole fetched batch: claiming further ahead than a lane is
            // about to reach would hold leases on photos nobody's processing
            // yet, risking the 120s lease expiring before a lane gets there.
            // Skipped at concurrency 1 (the default, Turbo off) -- there's
            // only one lane and one first item, so there's nothing to batch.
            // Falls back to each lane's own per-item claim call (unchanged)
            // if this fails or a filename isn't in the response.
            const preClaimedByFilename = new Map<string, { claimed?: boolean; leaseId?: string; processingRevision?: string; processingFence?: string; thumbnailUploadUrl?: string; reason?: string }>();
            if (workerCount > 1) {
                const firstWaveSteps = restrictStepsForModel(
                    restrictStepsForProcessingMode(requestedSteps, getRuntimeConfig().processingMode || 'browser'),
                    browserAiModelStateRef.current.status === 'available',
                );
                try {
                    const batchResponse = await postUpload('/upload/processing/claim-batch', {
                        items: pending.slice(0, workerCount).map((item: any) => ({
                            filename: String(item?.filename || ''),
                            steps: firstWaveSteps ? Array.from(firstWaveSteps) : undefined,
                        })),
                    });
                    const results = Array.isArray(batchResponse?.results) ? batchResponse.results : [];
                    for (const result of results) {
                        const filename = String(result?.filename || '');
                        if (filename) {
                            preClaimedByFilename.set(filename, result);
                        }
                    }
                } catch {
                    // Fall back to each lane claiming its own first item individually.
                }
            }
            let nextIndex = 0;
            const runDrainWorker = async (): Promise<void> => {
                const aiWorkerHandle = shouldUseAiWorker ? await createPersistentBrowserAiWorker() : undefined;
                try {
                    while (!browserProcessingCancelRef.current) {
                        const index = nextIndex;
                        nextIndex += 1;
                        if (index >= pending.length) {
                            return;
                        }
                        const filename = String(pending[index]?.filename || '');
                        const preClaimed = preClaimedByFilename.get(filename);
                        preClaimedByFilename.delete(filename);
                        await processOnePendingItem(pending[index], aiWorkerHandle, preClaimed);
                    }
                } finally {
                    aiWorkerHandle?.dispose();
                }
            };
            await Promise.all(Array.from({ length: workerCount }, () => runDrainWorker()));
            // Posting face-detection results enqueues a clustering job server-side;
            // wake the job poller so the "Grouping people…" indicator can show.
            if (browserProcessingNotification.processedCount > 0) {
                requestJobPoll();
            }
            const hasDeferredWork = browserProcessingDeferredRef.current.size > 0;
            const reconciledCount = browserProcessingNotification.processedCount
                + browserProcessingNotification.failedCount
                + browserProcessingNotification.skippedCount;
            const hasObservedWork = reconciledCount > 0 || hasDeferredWork;
            const shouldKeepNotification = hasDeferredWork
                || (isAutomaticPull
                    && hasObservedWork
                    && reconciledCount < browserProcessingNotification.totalCount);
            if (shouldKeepNotification) {
                syncBrowserProcessingNotification(
                    browserProcessingNotification,
                    hasDeferredWork ? 'Waiting for deferred face retries' : 'Continuing browser processing',
                );
            } else {
                // Looks done as of this batch, but don't finalize yet -- the next
                // photo (upload trickling in, or the next drain cycle) may still be
                // moments away. Debounce: only actually finalize after a real quiet
                // period with no further activity on this notification.
                if (browserProcessingFinalizeTimerRef.current !== null) {
                    window.clearTimeout(browserProcessingFinalizeTimerRef.current);
                }
                const notificationToFinalize = browserProcessingNotification;
                browserProcessingFinalizeTimerRef.current = window.setTimeout(() => {
                    browserProcessingFinalizeTimerRef.current = null;
                    // Some items can go quiet without ever being reconciled (lease lost
                    // to another tab, no runnable step for the current model state,
                    // etc.) -- clamp totalCount down to what was actually accounted for
                    // so "finished" never renders a stuck/empty bar like "0/1". Any
                    // truly still-pending work resurfaces via the next pending poll.
                    const finalReconciledCount = notificationToFinalize.processedCount
                        + notificationToFinalize.failedCount
                        + notificationToFinalize.skippedCount;
                    if (finalReconciledCount === 0) {
                        // A lost lease or eligibility change is not successful
                        // processing. Keep the result visible without a fake 0/0 bar.
                        updateNotification(notificationToFinalize.id, {
                            title: 'No photos processed',
                            details: 'No photos were processed in this browser. Another processor may hold the work, or the selected steps may not be available here. Check processing status before retrying.',
                            progress: undefined,
                        });
                    } else {
                        if (finalReconciledCount < notificationToFinalize.totalCount) {
                            notificationToFinalize.totalCount = finalReconciledCount;
                        }
                        syncBrowserProcessingNotification(
                            notificationToFinalize,
                            undefined,
                            'Processing photos finished',
                        );
                    }
                    if (browserProcessingNotificationRef.current === notificationToFinalize) {
                        browserProcessingNotificationRef.current = null;
                    }
                }, BROWSER_PROCESSING_FINALIZE_QUIET_MS);
            }
        } catch (err) {
            console.warn('Browser processing scheduler failed.', err);
        } finally {
            browserProcessingStartInFlightRef.current = false;
            if (isAutomaticPull && processedCount > 0 && !browserProcessingCancelRef.current) {
                window.setTimeout(() => {
                    void startBrowserProcessing();
                }, 0);
            }
        }
        return processedCount;
    }, [
        ensureBrowserProcessingNotification,
        syncBrowserProcessingNotification,
        updateNotification,
    ]);

    useEffect(() => {
        browserAiModelStateRef.current = browserAiModelState;
    }, [browserAiModelState]);


    useEffect(() => {
        const refreshLightweightBrowserAiState = () => {
            const unsupportedDetail = getBrowserAiUnsupportedReason();
            if (unsupportedDetail) {
                setBrowserAiModelState(browserAiUnsupportedState(unsupportedDetail));
                return;
            }
            setBrowserAiModelState((current: SharedBrowserAiModelState) => (
                current.status === 'checking' || current.status === 'unsupported'
                    ? browserAiIdleState()
                    : current
            ));
        };
        refreshLightweightBrowserAiState();
        const connection = (navigator as Navigator & { connection?: EventTarget }).connection;
        window.addEventListener('online', refreshLightweightBrowserAiState);
        window.addEventListener('offline', refreshLightweightBrowserAiState);
        connection?.addEventListener?.('change', refreshLightweightBrowserAiState);
        return () => {
            window.removeEventListener('online', refreshLightweightBrowserAiState);
            window.removeEventListener('offline', refreshLightweightBrowserAiState);
            connection?.removeEventListener?.('change', refreshLightweightBrowserAiState);
        };
    }, []);

    const loadBrowserAiModel = useCallback(async (): Promise<SharedBrowserAiModelState> => {
        const current = browserAiModelStateRef.current;
        if (browserAiLoadInFlightRef.current || current.status === 'loading' || current.status === 'checking' || current.status === 'available' || current.status === 'unsupported') {
            return current;
        }
        if (getRuntimeConfig().processingMode === 'backend') {
            // Deployment is configured to process everything server-side (ipworker);
            // never download the onnx/wasm/CLIP assets on the client at all --
            // that's the whole point of this mode for weak/low-power devices.
            const unsupported = browserAiUnsupportedState('Browser AI is disabled by this deployment (server-side processing mode).');
            setBrowserAiModelState(unsupported);
            return unsupported;
        }
        browserAiLoadInFlightRef.current = true;
        setBrowserAiModelState(browserAiLoadingState(current));
        setBrowserAiLoadProgress(null);
        // Warm the native face models (BlazeFace/ArcFace) alongside the vision worker
        // so all on-device AI is ready together once the user opts in.
        preloadNativeFaceModels();
        const notificationId = addNotification('Loading browser AI', 'Checking model manifest, cache, runtime, and warm-up.');
        const onProgress = (stage: BrowserAiLoadStage) => {
            setBrowserAiLoadProgress(stage);
            updateNotification(notificationId, { details: `${stage.label}… (${stage.index}/${stage.total})` });
        };
        try {
            let result: SharedBrowserAiModelState = current;
            for (let attempt = 1; attempt <= BROWSER_AI_LOAD_MAX_RETRIES + 1; attempt += 1) {
                try {
                    result = await acquireBrowserAiModel(onProgress);
                } catch (err) {
                    const detail = err instanceof Error ? err.message : 'unknown_error';
                    result = {
                        status: 'unavailable',
                        reason: 'unknown_error',
                        detail,
                        modelAvailability: 'unavailable',
                        modelCacheStatus: 'failed',
                        runtime: 'browser-ai-worker',
                        modelAcquisitionMs: 0,
                    };
                }
                // Only retry failures that look transient (a cold-tab race, a load that
                // simply broke). Network-gated reasons (offline/poor-network/save-data)
                // and unsupported-runtime are excluded -- retrying blindly won't fix
                // those, and the online/connection-change listener above already
                // re-arms the button once conditions actually change.
                const canRetry = result.status === 'unavailable' && !isBrowserAiNetworkRetryReason(result.reason);
                if (!canRetry || attempt > BROWSER_AI_LOAD_MAX_RETRIES) {
                    break;
                }
                updateNotification(notificationId, {
                    details: `${formatBrowserAiReason(result)} — retrying (${attempt}/${BROWSER_AI_LOAD_MAX_RETRIES})…`,
                });
                await new Promise((resolve) => window.setTimeout(resolve, browserAiLoadRetryDelayMs(attempt)));
            }
            setBrowserAiModelState(result);
            if (result.status === 'available') {
                updateNotification(notificationId, {
                    title: 'Browser AI ready',
                    details: `Model loaded${result.modelVersion ? ` (${result.modelVersion})` : ''}.`,
                });
                // Dynamically import tesseract.js so OCR becomes available when
                // the user loads Browser AI. Await the import so the initial
                // backfill run can include OCR; if import fails, still proceed
                // to start processing.
                try {
                    if (typeof window !== 'undefined' && !(window as any).Tesseract) {
                        const mod = await import('tesseract.js');
                        (window as any).Tesseract = (mod as any).default || mod;
                        updateNotification(notificationId, {
                            title: 'Browser AI ready (OCR available)',
                            details: `Model loaded${result.modelVersion ? ` (${result.modelVersion})` : ''}. OCR engine ready.`,
                        });
                    }
                } catch {
                    // Ignore failures; proceed to start processing without OCR.
                }
                // Drain any photos that were uploaded while AI was off (backfill).
                window.setTimeout(() => { void startBrowserProcessing(); }, 0);
            } else {
                updateNotification(notificationId, {
                    title: result.status === 'unsupported' ? 'Browser AI unsupported' : 'Browser AI unavailable',
                    details: String(formatBrowserAiReason(result)),
                });
            }
        } finally {
            browserAiLoadInFlightRef.current = false;
            setBrowserAiLoadProgress(null);
        }
        return browserAiModelStateRef.current;
    }, [addNotification, updateNotification, startBrowserProcessing]);

    // Driven by the keep-alive heartbeat worker on every tick. startBrowserProcessing
    // self-guards against overlapping runs, so a no-op tick is cheap.
    const pumpBrowserProcessing = useCallback(() => {
        void startBrowserProcessing();
    }, [startBrowserProcessing]);

    useEffect(() => {
        pumpBrowserProcessingRef.current = pumpBrowserProcessing;
    }, [pumpBrowserProcessing]);

    // Own a single keep-alive controller for the lifetime of the provider. It is
    // started/stopped from startBrowserProcessing as the queue gains/loses work.
    useEffect(() => {
        const keepAlive = new BackgroundKeepAlive({
            onTick: () => pumpBrowserProcessingRef.current?.(),
            intervalMs: BROWSER_PROCESSING_HEARTBEAT_INTERVAL_MS,
            onStateChange: (active) => {
                setBrowserProcessingActive(active);
            },
        });
        keepAliveRef.current = keepAlive;
        return () => {
            keepAlive.dispose();
            keepAliveRef.current = null;
        };
    }, []);

    useEffect(() => {
        if (browserAiModelState.status !== 'available' || browserProcessingDeferredRef.current.size === 0) {
            return;
        }
        const items = Array.from(browserProcessingDeferredRef.current.entries()).map(([filename, rotation]) => ({
            filename,
            rotation,
        }));
        browserProcessingDeferredRef.current.clear();
        void startBrowserProcessing({ actions: ['faces'], items, force: true });
    }, [browserAiModelState.status, startBrowserProcessing]);

    useEffect(() => {
        // Flush faces that were deferred (e.g. background-throttled) when the tab
        // regains focus. Only runs when browser AI is already loaded; we never
        // auto-load the model here — that stays a manual, user-initiated action.
        const retryDeferredBrowserFaces = () => {
            if (document.visibilityState !== 'visible' || browserProcessingDeferredRef.current.size === 0) {
                return;
            }
            if (browserAiModelStateRef.current.status !== 'available') {
                return;
            }
            const items = Array.from(browserProcessingDeferredRef.current.entries()).map(([filename, rotation]) => ({
                filename,
                rotation,
            }));
            browserProcessingDeferredRef.current.clear();
            void startBrowserProcessing({ actions: ['faces'], items, force: true });
        };
        window.addEventListener('visibilitychange', retryDeferredBrowserFaces);
        window.addEventListener('focus', retryDeferredBrowserFaces);
        return () => {
            window.removeEventListener('visibilitychange', retryDeferredBrowserFaces);
            window.removeEventListener('focus', retryDeferredBrowserFaces);
        };
    }, [startBrowserProcessing]);

    const uploadFileInChunks = useCallback(async (
        file: File,
        options?: {
            startByte?: number;
            existingUploadId?: string;
            existingBlockIds?: string[];
            waveAdmission?: Record<string,string>;
            // Needed only for the fresh/batched init path -- flushInitBatch
            // registers this batch's items via these right before building
            // the /upload/init-batch request (see registerWaveItemsBatch).
            fileMeta?: PersistedUploadFile;
            session?: PersistedUploadSession;
            existingBlobName?: string;
            onChunkCommitted?: (bytesReceived: number) => void;
            onUploadInitialized?: (uploadId: string, blobName: string, sha256: string, targets: UploadAssetTargets) => void;
            onBlockCommitted?: (blockIds: string[], chunkSizeBytes: number) => void;
            onFinalizeStarted?: () => void;
            // Fired once, right after the init call resolves, with elapsed ms
            // (covers coalescing wait + real network/backend round trip, not
            // hash time -- timed from just before the call). Lets a caller
            // re-evaluate fileParallelism using this file's real post-warm-up
            // latency instead of the pre-upload guess -- see the lane
            // re-evaluation block in the caller.
            onInitLatencyMs?: (ms: number) => void;
            signal?: AbortSignal;
            chunkSizeBytes?: number;
            blockConcurrency?: number;
            precomputedSha256?: string;
        },
    ): Promise<{ skippedDuplicate: true; filename: string } | { skippedDuplicate: false; sha256: string; uploadId: string;
        hashClaim: { result: Promise<{ finalized: boolean; filename?: string }>;
            settle: (result: { finalized: boolean; filename?: string }) => void } }> => {
        if (uploadStopRequestedRef.current || options?.signal?.aborted) {
            throw new Error(UPLOAD_STOPPED_ERROR);
        }
        const sha256 = options?.precomputedSha256 || await computeSha256(file, options?.signal);
        if (uploadStopRequestedRef.current || options?.signal?.aborted) {
            throw new Error(UPLOAD_STOPPED_ERROR);
        }
        let hashClaim: {
            result: Promise<{ finalized: boolean; filename?: string }>;
            settle: (result: { finalized: boolean; filename?: string }) => void;
        } | null = null;
        for (;;) {
            if (knownHashesRef.current.has(sha256) || libraryHashesRef.current.has(sha256)) {
                // Already have this content under some filename -- skip the network
                // transfer entirely (no /upload/init, no blob staging, no finalize).
                return { skippedDuplicate: true, filename: knownHashesRef.current.get(sha256) || libraryHashesRef.current.get(sha256) || file.name };
            }
            const activeClaim = activeUploadHashClaimsRef.current.get(sha256);
            if (!activeClaim) {
                let settle!: (result: { finalized: boolean; filename?: string }) => void;
                const result = new Promise<{ finalized: boolean; filename?: string }>(resolve => { settle = resolve; });
                hashClaim = { result, settle };
                activeUploadHashClaimsRef.current.set(sha256, hashClaim);
                break;
            }
            // Do not optimistically discard the follower. Wait until the leader
            // is actually finalized; if it fails, loop and atomically compete to
            // take ownership of the released hash.
            const leaderResult = await new Promise<{ finalized: boolean; filename?: string }>((resolve, reject) => {
                const abort = () => reject(new Error(UPLOAD_STOPPED_ERROR));
                if (options?.signal?.aborted || uploadStopRequestedRef.current) {
                    abort();
                    return;
                }
                options?.signal?.addEventListener('abort', abort, { once: true });
                activeClaim.result.then(resolve, reject).finally(() => options?.signal?.removeEventListener('abort', abort));
            });
            if (leaderResult.finalized) {
                return { skippedDuplicate: true, filename: leaderResult.filename || file.name };
            }
        }
        try {
            // Resumes carry an existing uploadId and must go straight to
            // single-file /upload/init (it needs to reuse the SAME reserved
            // blob/uploadId, which /upload/init-batch doesn't support -- see
            // its docstring). Fresh uploads coalesce into /upload/init-batch.
            const initStartedAt = performance.now();
            const initResponse = options?.existingUploadId
                ? await postInitWithRetry({
                    filename: file.name,
                    totalSize: file.size,
                    sha256,
                    directToBlob: true,
                    uploadId: options.existingUploadId,
                    ...options.waveAdmission,
                    ...(isVideoFilename(file.name) ? {includeMetadata: true} : getRuntimeConfig().browserUploadPreparation ? {includePreview: true, includeMetadata: true} : {}),
                }, options?.signal)
                : await requestBatchedInit(options!.fileMeta!, options!.session!, file.size, sha256);
            options?.onInitLatencyMs?.(performance.now() - initStartedAt);
            if (initResponse?.alreadyStored === true && typeof initResponse.filename === 'string' && initResponse.filename) {
                // A resume whose earlier finalize stored the photo but never
                // got its reply back (a 503 or a lost response). The server
                // holds these exact bytes, so there is nothing to stage:
                // settle the file as done instead of re-uploading or failing.
                knownHashesRef.current.set(sha256, initResponse.filename);
                if (hashClaim && activeUploadHashClaimsRef.current.get(sha256) === hashClaim) {
                    activeUploadHashClaimsRef.current.delete(sha256);
                    hashClaim.settle({ finalized: true, filename: initResponse.filename });
                }
                return { skippedDuplicate: true, filename: initResponse.filename };
            }
            const blobName = typeof initResponse?.blobName === 'string' ? initResponse.blobName : '';
            if (typeof initResponse?.uploadId === 'string' && initResponse.uploadId) {
                options?.onUploadInitialized?.(initResponse.uploadId, blobName, sha256, initResponse);
            }
            if (typeof initResponse?.blobUrl !== 'string' || !initResponse.blobUrl) {
                throw new Error('Blob upload URL was not returned by the backend.');
            }
            const configuredChunkSize = Math.min(
                MAX_BACKEND_UPLOAD_CHUNK_BYTES,
                Math.max(512 * 1024, options?.chunkSizeBytes || DEFAULT_UPLOAD_PROFILE.chunkSizeBytes),
            );
            // Cap to a parallel-friendly block size. This is resume-stable: the block
            // size we settle on is persisted (via onBlockCommitted) and fed back as
            // options.chunkSizeBytes on resume, so the block layout never shifts
            // between runs.
            const resumedBlocks = !!options?.existingBlockIds?.length;
            const stagingBlockSize = resumedBlocks
                ? configuredChunkSize
                : Math.min(configuredChunkSize, getRuntimeConfig().uploadBlockMode === 'fixed'
                    ? currentUploadBlockBytes()
                    : blockBytesForFile(file.size, currentUploadBlockBytes(), options?.blockConcurrency || TARGET_CONCURRENT_UPLOAD_BLOCKS));
            const chunkSize = file.size <= stagingBlockSize ? file.size : stagingBlockSize;
            const BlockBlobClient = await loadBlockBlobClient();
            const blockBlobClient = new BlockBlobClient(initResponse.blobUrl);
            // Fresh small originals need one atomic PUT, not a block PUT plus
            // a block-list commit. Keep retries bounded to the explicit limit
            // above and retain the block checkpoint path for every resume.
            const singlePut = file.size > 0 && file.size <= stagingBlockSize
                && !options?.existingUploadId && !options?.existingBlockIds?.length;

            // Enumerate every block up front. Block IDs are derived from the block
            // index, so blocks can be staged out of order and in parallel — the final
            // commitBlockList still lists them in index order.
            const allBlocks: Array<{ blockIndex: number; start: number; end: number }> = [];
            for (let start = 0; start < file.size; start += chunkSize) {
                const end = Math.min(start + chunkSize, file.size);
                allBlocks.push({ blockIndex: Math.floor(start / chunkSize), start, end });
            }

            // Index-aligned block-id map (dense, '' = not yet staged). Keeping it
            // aligned by block index — instead of compacting with filter(Boolean) —
            // is what lets out-of-order parallel staging persist a correct resume
            // checkpoint and commit the blocks in the right order.
            //
            // Only trust locally-cached block IDs from a prior run if this init
            // handed back the SAME blob they were staged against. A resumed
            // /upload/init can legitimately return a DIFFERENT blob than last
            // time -- e.g. reserve_pending_anonymous_blob's content-hash check
            // (see backend/storage_utils.py) decides the filename's pending
            // reservation actually belongs to a different upload and mints a
            // fresh one. Blindly replaying old block IDs against a blob they
            // were never staged on is exactly what produces Azure's
            // "InvalidBlockList" error at commit time -- and since it never
            // gets recorded here as a match, this run correctly restages
            // everything from scratch instead of repeating the failure.
            const priorBlockIds = (options?.existingBlobName && options.existingBlobName === blobName)
                ? (options?.existingBlockIds || [])
                : [];
            const blockIds: string[] = allBlocks.map(({ blockIndex }) => priorBlockIds[blockIndex] || '');

            // Resume: skip blocks already staged in a previous run and seed progress
            // with their bytes.
            let committedBytes = 0;
            for (const { blockIndex, start, end } of allBlocks) {
                if (blockIds[blockIndex]) {
                    committedBytes += end - start;
                }
            }
            if (committedBytes > 0) {
                options?.onChunkCommitted?.(committedBytes);
            }

            const pendingBlocks = allBlocks.filter(({ blockIndex }) => !blockIds[blockIndex]);
            const stageConcurrency = Math.max(1, Math.min(
                options?.blockConcurrency || TARGET_CONCURRENT_UPLOAD_BLOCKS,
                pendingBlocks.length,
            ));

            // Bounded worker pool: workers pull blocks off a shared cursor so at most
            // `stageConcurrency` stageBlock requests are in flight for this file.
            let blockCursor = 0;
            const stageWorker = async () => {
                while (true) {
                    if (uploadStopRequestedRef.current || options?.signal?.aborted) {
                        throw new Error(UPLOAD_STOPPED_ERROR);
                    }
                    const cursor = blockCursor;
                    blockCursor += 1;
                    if (cursor >= pendingBlocks.length) {
                        return;
                    }
                    const { blockIndex, start, end } = pendingBlocks[cursor];
                    const blockId = btoa(`block-${String(blockIndex).padStart(8, '0')}`);

                    let lastError: unknown = null;
                    for (let attempt = 0; attempt < 3; attempt += 1) {
                        try {
                            const connection = await blobHostGate.acquire(options?.signal ?? new AbortController().signal);
                            if (!connection) throw new Error(UPLOAD_STOPPED_ERROR);
                            const blockStartedAt = performance.now();
                            try {
                                await blockBlobClient.stageBlock(blockId, file.slice(start, end), end - start, {
                                    abortSignal: options?.signal,
                                });
                                reportUploadBlock(end - start, performance.now() - blockStartedAt, true);
                            } catch (stageErr) {
                                if (!isAbortUploadError(stageErr)) reportUploadBlock(end - start, performance.now() - blockStartedAt, false);
                                throw stageErr;
                            } finally {
                                connection();
                            }
                            blockIds[blockIndex] = blockId;
                            // committedBytes is a running total (not a contiguous
                            // offset), so it stays monotonic even as blocks finish out
                            // of order — safe for the progress + resume bookkeeping.
                            committedBytes += end - start;
                            options?.onChunkCommitted?.(committedBytes);
                            // Persist the index-aligned map (with '' holes) so a
                            // resume can tell exactly which blocks still need staging.
                            options?.onBlockCommitted?.([...blockIds], chunkSize);
                            lastError = null;
                            break;
                        } catch (err) {
                            if (isRetriableUploadError(err)) {
                                await waitForUploadRetry(100 * Math.pow(2, attempt),
                                    options?.signal || uploadRetryStopRef.current.signal);
                            }
                            lastError = err;
                        }
                    }

                    if (lastError) {
                        throw lastError;
                    }
                }
            };

            const transferHeartbeat = setInterval(() => {
                void postUpload('/upload/transfer-heartbeat', {}).catch(() => undefined);
            }, UPLOAD_TRANSFER_HEARTBEAT_MS);
            try {
                if (!singlePut) {
                    await Promise.all(Array.from({ length: stageConcurrency }, () => stageWorker()));
                }
            } finally {
                clearInterval(transferHeartbeat);
            }

            const finalBlockIds = blockIds.filter(Boolean);
            if (!singlePut && finalBlockIds.length === 0) {
                throw new Error('No upload blocks were staged.');
            }
            options?.onFinalizeStarted?.();
            const singlePutHeartbeat = singlePut ? setInterval(() => {
                void postUpload('/upload/transfer-heartbeat', {}).catch(() => undefined);
            }, UPLOAD_TRANSFER_HEARTBEAT_MS) : null;
            try {
                const commitOptions = {
                    abortSignal: options?.signal,
                    blobHTTPHeaders: {
                        blobContentType: file.type || 'application/octet-stream',
                    },
                };
                if (singlePut) {
                    for (let attempt = 0; ; attempt++) {
                        if (uploadStopRequestedRef.current || options?.signal?.aborted) {
                            throw new Error(UPLOAD_STOPPED_ERROR);
                        }
                        try {
                            const connection = await blobHostGate.acquire(options?.signal ?? new AbortController().signal);
                            if (!connection) throw new Error(UPLOAD_STOPPED_ERROR);
                            const putStartedAt = performance.now();
                            try {
                                await blockBlobClient.upload(file, file.size, commitOptions);
                                reportUploadBlock(file.size, performance.now() - putStartedAt, true);
                            } catch (putErr) {
                                if (!isAbortUploadError(putErr)) reportUploadBlock(file.size, performance.now() - putStartedAt, false);
                                throw putErr;
                            } finally {
                                connection();
                            }
                            break;
                        } catch (error) {
                            if (isAbortUploadError(error) || !isRetriableUploadError(error) || attempt >= 2) throw error;
                            await waitForUploadRetry(100 * 2 ** attempt,
                                options?.signal || uploadRetryStopRef.current.signal);
                        }
                    }
                } else {
                    const connection = await blobHostGate.acquire(options?.signal ?? new AbortController().signal, BLOB_PRIORITY_SMALL);
                    if (!connection) throw new Error(UPLOAD_STOPPED_ERROR);
                    try {
                        await blockBlobClient.commitBlockList(finalBlockIds, commitOptions);
                    } finally {
                        connection();
                    }
                }
            } catch (commitErr) {
                // abortSignal only tears down the client's view of the request --
                // once Azure has received the commit, it finishes server-side
                // regardless, so an AbortError here doesn't mean the commit
                // actually failed. Treating it as a failure would mark this file
                // non-'done', routing it into /upload/cancel's cleanup, which
                // deletes any blob it can't prove was finalized -- deleting bytes
                // that, per this check, just landed successfully. Verify with a
                // signal-free getProperties() (Stop must not cancel this check)
                // before deciding which way to go.
                if (!isAbortUploadError(commitErr)) {
                    throw commitErr;
                }
                let committedSize = -1;
                try {
                    const props = await blockBlobClient.getProperties();
                    committedSize = props.contentLength ?? -1;
                } catch {
                    throw commitErr;
                }
                if (committedSize !== file.size) {
                    throw commitErr;
                }
            } finally {
                if (singlePutHeartbeat !== null) clearInterval(singlePutHeartbeat);
            }
            if (singlePut) options?.onChunkCommitted?.(file.size);
            // The bytes are now durably committed to blob storage -- everything
            // left (register/dedup/queue this upload via /upload/finalize) is
            // backend bookkeeping, not data transfer, and measured at 20-90s+
            // per file under load (see the upload-speed investigation this
            // session). Returning here instead of also awaiting finalize lets
            // the caller immediately reuse this lane for the next file's
            // blocks while finalize runs in the background (finalizeUploadedFile
            // in runUploadSession) -- staying in this function to await it was
            // leaving lanes idle ~80% of the time even though each chunk itself
            // transfers fast.
            return { skippedDuplicate: false, sha256, uploadId: initResponse.uploadId, hashClaim };
        } catch (err) {
            if (hashClaim && activeUploadHashClaimsRef.current.get(sha256) === hashClaim) {
                activeUploadHashClaimsRef.current.delete(sha256);
                hashClaim.settle({ finalized: false });
            }
            // Evict a matching cached identity on failure so a later attempt
            // revalidates it through the backend.
            if (knownHashesRef.current.get(sha256) === file.name) {
                knownHashesRef.current.delete(sha256);
            }
            throw err;
        }
    }, []);

    const cleanupUnfinishedUploadArtifacts = useCallback(async (session: PersistedUploadSession) => {
        const unfinished = session.files
            .filter((file) => file.status !== 'done')
            .filter((file) => Boolean(file.uploadId))
            .map((file) => ({ filename: file.name, uploadId: file.uploadId || '' }));
        if (unfinished.length > 0) {
            try {
                await postUpload('/upload/cancel', { files: unfinished });
            } catch (err) {
                if (isSessionRejectedError(err)) throw err;
                addNotification('Upload cleanup warning', getUploadErrorMessage(err, 'Some upload records could not be removed.'));
            }
        }
    }, [addNotification]);

    const runUploadSession = useCallback(async (
        session: PersistedUploadSession,
        options: { resumed?: boolean; notificationId?: string; uploadProfile?: UploadProfile; fileKeys?: Set<string>;
            preflightSkippedDuplicateCount?: number } = {},
    ) => {
        if (isResumingUploadRef.current || uploadDiscardInProgressRef.current) {
            return;
        }

        const filesToProcess = options.fileKeys
            ? session.files.filter((file) => file.status !== 'done' && options.fileKeys?.has(file.key))
            : session.files.filter((file) => file.status !== 'done');
        if (filesToProcess.length === 0) {
            return;
        }

        isResumingUploadRef.current = true;
        uploadRetryStopRef.current = new AbortController();
        const uploadRunGeneration = uploadRunGenerationRef.current + 1;
        const uploadBatchId = crypto.randomUUID();
        const telemetryStartedAt = performance.now();
        const selectedVideos = filesToProcess.filter(file => isVideoFilename(file.name)).length;
        const batchTelemetry = (phase: 'start' | 'end', counts = {}) => {
            void postUpload('/upload/telemetry', {batchId: uploadBatchId, phase,
                selected: filesToProcess.length, photos: filesToProcess.length - selectedVideos,
                videos: selectedVideos, elapsedMs: Math.round(performance.now() - telemetryStartedAt), ...counts}).catch(() => {});
        };
        batchTelemetry('start');
        uploadRunGenerationRef.current = uploadRunGeneration;
        // Never wait for library hashes: each file checks the current map just
        // before transfer, so a background result also benefits this ongoing upload.
        const pickerPrefetch = pickerHashPrefetchRef.current;
        pickerHashPrefetchRef.current = null;
        if (!pickerPrefetch || Date.now() - pickerPrefetch.startedAt >= 60000) {
            void fetchKnownHashes();
        }
        setUploading(true);
        uploadingRef.current = true;
        // Hold the wake lock for the whole transfer, not just the post-upload
        // processing pass -- a large batch can take long enough for the laptop
        // to autolock mid-transfer otherwise.
        keepAliveRef.current?.start();
        setPendingUploadSessionLive(null);
        // Finished files leave `session.files` (UploadSessionStore.remove) but stay counted here,
        // so a resumed upload continues from its real total instead of restarting at zero.
        const completedBefore = session.completedCount ?? 0;
        const totalCount = session.files.length + completedBefore;
        let totalUploaded = session.files.filter((file) => file.status === 'done').length + completedBefore;
        let totalFailed = 0;
        let totalUnsupported = 0;
        let totalSkippedDuplicates = session.files.filter((file) => file.skippedDuplicate).length
            + (session.completedSkippedCount ?? 0)
            + (options.preflightSkippedDuplicateCount || 0);
        const previouslyUploaded = totalUploaded;
        const previouslySkipped = totalSkippedDuplicates;
        // A resume (Pause then Resume, Retry) has no warm-up of its own, so it sized its lanes from the
        // browser's rtt/downlink guess alone; a conservative guess ran ~20 files/min for the first minutes
        // (2026-11-20) until the first init's latency raised the lane count. Reuse this tab's last real
        // reading, however old: a stale reading still beats none. Size lanes from the files still to send.
        const lastProbe = lastWarmProbeRef.current;
        const uploadProfile = options.uploadProfile || getAdaptiveUploadProfile(filesToProcess, {
            measuredRttMs: lastProbe && lastProbe.ms > 0 ? lastProbe.ms : undefined,
        });
        const uploadStartedAt = Date.now();
        let transferredBytesThisRun = 0;
        const lastCommittedBytesByFile = new Map<string, number>();

        // Sliding window, not a lifetime average -- a lifetime average (total
        // bytes / total elapsed since uploadStartedAt) means a slow patch
        // (e.g. the tab was backgrounded and the browser throttled it) drags
        // the reported rate down for the rest of the run, and it only
        // recovers asymptotically once conditions improve -- for a large
        // batch that reads as "speed never comes back" even though the real
        // transfer is back to full speed. Only the last RATE_WINDOW_MS of
        // progress is used, so the displayed number tracks current
        // conditions instead of the whole session's history.
        const RATE_WINDOW_MS = 10 * 60 * 1000;
        const rateSamples: Array<{ t: number; bytes: number }> = [{ t: uploadStartedAt, bytes: 0 }];
        const recordRateSample = () => {
            const now = Date.now();
            rateSamples.push({ t: now, bytes: transferredBytesThisRun });
            while (rateSamples.length > 1 && now - rateSamples[0].t > RATE_WINDOW_MS) {
                rateSamples.shift();
            }
        };
        const currentUploadRate = () => {
            const now = Date.now();
            const oldest = rateSamples[0];
            const elapsedSeconds = Math.max((now - oldest.t) / 1000, 0.001);
            return Math.max(0, transferredBytesThisRun - oldest.bytes) / elapsedSeconds / MB;
        };

        setUploadProgress({ uploadedCount: totalUploaded, totalCount, failedCount: totalFailed,
            skippedDuplicateCount: totalSkippedDuplicates, mbPerSecond: 0 });
        // A resume continues the entry the pause left behind, so the list tells one story per upload.
        const earlier = options.resumed ? notificationsRef.current.find((n) => n.story?.sessionId === session.id) : undefined;
        const reuseId = options.notificationId || earlier?.id;
        let story: UploadStory = {
            ...(earlier?.story ?? {}), sessionId: session.id, state: 'uploading',
            ...(earlier?.story?.pausedAt ? { resumedAt: Date.now() } : {}),
        };
        const setStory = (patch: Partial<UploadStory>): UploadStory => { story = { ...story, ...patch }; return story; };
        const notificationId = reuseId || addNotification(
            options.resumed ? 'Upload resumed' : 'Upload started',
            options.resumed ? `Processing ${plural(totalCount, 'persisted file')}.` : `Uploading ${plural(totalCount, 'file')} with ${plural(uploadProfile.fileParallelism, 'lane')}.`,
            {
                uploadedCount: totalUploaded,
                totalCount,
                failedCount: totalFailed,
                skippedDuplicateCount: totalSkippedDuplicates,
                mbPerSecond: 0,
            },
        );
        const updateUploadNotification = (updates: Partial<AppNotification>) => {
            if (updates.progress && uploadRunGenerationRef.current === uploadRunGeneration) {
                setUploadProgress(updates.progress);
            }
            // Any ending the code reports by title (failed, stopped, expired) must not leave the entry saying it is uploading.
            const ended = updates.title && !updates.story && story.state === 'uploading' && /fail|stopped|expired/i.test(updates.title);
            updateNotification(notificationId, ended ? { ...updates, story: setStory({ state: 'failed' }) } : updates);
        };
        if (!reuseId) updateNotification(notificationId, { story });
        if (reuseId) {
            updateUploadNotification({
                title: 'Upload in progress',
                story,
                details: `Uploaded ${totalUploaded}/${plural(totalCount, 'file')}. Skipped duplicates: ${totalSkippedDuplicates}.`,
                progress: {
                    uploadedCount: totalUploaded,
                    totalCount,
                    failedCount: totalFailed,
                    skippedDuplicateCount: totalSkippedDuplicates,
                    mbPerSecond: 0,
                },
            });
        }

        const normalized: PersistedUploadSession = {
            ...session,
            files: session.files.map((file) => (
                file.status === 'done' || (options.fileKeys && !options.fileKeys.has(file.key))
                    ? file
                    : { ...file, status: 'pending', error: undefined }
            )),
        };
        let leaseExpiryError: Error | undefined;
        // Covers registration, hashing, direct transfers and finalization. One
        // timer per active upload; a sleeping/offline browser cannot renew it.
        const leaseHeartbeat=setInterval(() => {
            void heartbeatWaveSession(normalized).catch(error => {
                if (error?.code !== 'upload_session_expired' || uploadRunGenerationRef.current !== uploadRunGeneration) return;
                leaseExpiryError = error;
                quiesceWaveShadowSession(normalized);
                uploadStopRequestedRef.current = true;
                uploadRetryStopRef.current.abort();
                uploadAbortControllersRef.current.forEach(controller => controller.abort());
                queuedUploadBatchesRef.current.forEach(files => { void cancelQueuedWaveSelection(files).catch(() => undefined); });
                queuedUploadBatchesRef.current = [];
                setQueuedUploadFileCount(0);
                setUploadError(error.message);
            });
        },UPLOAD_TRANSFER_HEARTBEAT_MS);
        const pendingFinalizeTasks = new Set<Promise<void>>();
        const awaitingPreparation = new Set<Promise<unknown>>();
        const uploadDeviceConstrained = isConstrainedUploadDevice();
        const uploadPreparation = new UploadPreparationPipeline(uploadPreparationLimits({
            parallel: getRuntimeConfig().uploadPreparationParallel !== false,
            constrained: uploadDeviceConstrained,
            cores: typeof navigator.hardwareConcurrency === 'number' && navigator.hardwareConcurrency > 0 ? navigator.hardwareConcurrency : undefined,
        }), uploadDeviceConstrained);
        let uploadEndReason: UploadEndReason = 'failed';
        let admissionReady = false;
        // Tracks this run's own terminal outcomes independent of
        // uploadSessionStoreRef, which gets nulled by clearPersistedSession
        // on a fully successful run before the `finally` block below runs --
        // relying on that ref there would read every file back as whatever
        // stale status `normalized`/`session` captured at the start.
        const waveShadowFileOutcomes = new Map<string, Pick<PersistedUploadFile, 'status' | 'skippedDuplicate' | 'waveAcceptedFilename'>>();
        // A few of this run's new photos, for the finished notification's thumbnail strip.
        const stripPhotos: string[] = [];
        const waveSessionId = waveLiveEnabled() ? waveParentFor(session)?.id : undefined;
        const uploadedNotice = (): Partial<AppNotification> => {
            const newCount = totalUploaded - totalSkippedDuplicates;
            const title = newCount > 0 ? `${plural(newCount, 'item')} uploaded` : 'Nothing new to upload';
            const details = [
                totalSkippedDuplicates > 0 ? `Skipped ${plural(totalSkippedDuplicates, 'duplicate')}.` : '',
                newCount > 0 ? 'They show in Photos once processed.' : 'Everything was already in your library.',
            ].filter(Boolean).join(' ');
            const watched = newCount > 0 && !!waveSessionId;
            return {
                // While the server works the entry reads "Processing photos"; the poll below
                // turns this same entry into the final summary (the server reports no counts
                // mid-wave, so there is no progress bar).
                title: watched ? 'Processing photos' : title,
                details: watched ? `${title}${totalSkippedDuplicates > 0 ? `, ${plural(totalSkippedDuplicates, 'duplicate')} skipped` : ''}. Processing on the server.` : details,
                ...(stripPhotos.length > 0 ? { photos: [...stripPhotos] } : {}),
                // Ask the server how processing went once the wave this upload joined completes.
                ...(watched ? { processing: { sessionId: waveSessionId!, since: Date.now(), restore: { title, details } } } : {}),
            };
        };
        const cleanupStoppedUpload = async (latest: PersistedUploadSession): Promise<boolean> => {
            // Committed files may still be finalizing when Stop rejects the
            // transfer workers. Never delete their reservations/blobs while
            // finalization is using them. Keep the checkpoint until closure
            // succeeds, including results returned after Stop was requested.
            await Promise.allSettled(Array.from(pendingFinalizeTasks));
            if (uploadRunGenerationRef.current!==uploadRunGeneration) return false;
            const stopped={
                ...latest,
                files: latest.files.map(file => ({ ...file, ...waveShadowFileOutcomes.get(file.key) })),
            };
            try {
                await cleanupUnfinishedUploadArtifacts(stopped);
                await stopWaveShadowSession(stopped);
                return uploadRunGenerationRef.current===uploadRunGeneration;
            } catch (error) {
                if (uploadRunGenerationRef.current!==uploadRunGeneration) return false;
                setPendingUploadSessionLive(stopped);
                const message=getUploadErrorMessage(error,'Upload stopped locally. Server closure needs retry; use Discard.');
                setUploadError(message);
                addNotification('Upload stopped; closure pending',message);
                return false;
            }
        };
        try {
            persistSession(normalized);
            const pendingFiles = normalized.files.filter((file) => (
                file.status !== 'done' && (!options.fileKeys || options.fileKeys.has(file.key))
            ));
            // Put only a small startup window on the critical path. A rolling
            // producer below admits a bounded look-ahead as workers consume it;
            // init-batch remains the exact, fail-closed admission path.
            let requestedAdmissionCount = 0;
            let rollingWaveAdmission: Promise<void> = Promise.resolve();
            if (waveLiveEnabled() && pendingFiles.length) {
                const startupFiles=pendingFiles.slice(0,WAVE_STARTUP_ADMISSION_SIZE);
                await registerWaveItemsBatch(normalized,startupFiles,false);
                requestedAdmissionCount = startupFiles.length;
            }
            if (uploadRunGenerationRef.current !== uploadRunGeneration) return;
            admissionReady = true;

            // Split the connection budget across the active file lanes: with one
            // big file the lane gets the full budget (so its blocks stage in
            // parallel), while many files each get one connection.
            const activeLaneCount = Math.min(uploadProfile.fileParallelism, Math.max(1, pendingFiles.length));
            // Mutable: can grow mid-session if the first file's real
            // post-warm-up init latency (onInitLatencyMs, wired into worker()
            // below) turns out much better than the pre-upload guess assumed
            // -- e.g. getAdaptiveUploadProfile pinned fileParallelism to 1
            // because the warm-up probe landed during a cold start rather
            // than genuine network congestion. activeLaneCount itself (used
            // for the initial spawn count below and the later retry pass)
            // stays untouched by this.
            let laneBudget = activeLaneCount;
            // Dynamic lanes: the controller owns the count, so the one-shot raise from the first
            // init latency below stays off. liveWorkers counts running worker loops so a loop can
            // stop between files when the controller lowers the count.
            const dynamicLanes = dynamicUploadLanesEnabled(activeLaneCount) && pendingFiles.length > activeLaneCount;
            let liveWorkers = 0;
            let lanesActive = dynamicLanes;
            let laneReevaluationDone = pendingFiles.length <= activeLaneCount;
            const currentBlockConcurrency = () => Math.max(1, Math.round(TARGET_CONCURRENT_UPLOAD_BLOCKS / laneBudget));

            const parallelThumbnailTasks = new Set<Promise<void>>();

            const refillWaveAdmission = (consumedThrough: number) => {
                if (!waveLiveEnabled() || requestedAdmissionCount >= pendingFiles.length
                    // Count what is already requested, not only what has
                    // completed: while a refill is in flight the completed
                    // count is stale, so every file a lane took would fire its
                    // own one-file refill (about 150 small /items calls a
                    // minute, queued ahead of init batches, 2026-11-27).
                    || requestedAdmissionCount - consumedThrough > WAVE_ADMISSION_LOW_WATER) return;
                // Keep refilling while finalizes are pending. This used to stop
                // at the first finalize, which left the window empty for the
                // rest of the run: every init batch then registered its own 24
                // files through one serial queue (about 2.5 s per batch on a
                // 3.4k-file upload, 2026-11-27), and wrote the same shared wave
                // rows ~8x as often as one 192-file refill does.
                const target = Math.min(pendingFiles.length, consumedThrough + WAVE_ADMISSION_HIGH_WATER);
                if (target <= requestedAdmissionCount) return;
                const start = requestedAdmissionCount;
                requestedAdmissionCount = target;
                rollingWaveAdmission = rollingWaveAdmission.then(async () => {
                    try {
                        await registerWaveItemsBatch(normalized, pendingFiles.slice(start, target), false);
                    } catch {
                        // Do not reserve the failed range. Exact init admission
                        // remains fail-closed and retries only files workers use.
                        requestedAdmissionCount = Math.min(requestedAdmissionCount, start);
                    }
                });
            };

            const kickOffThumbnailForFile = (file: File, filename: string, blobName?: string) => {
                if (isVideoFilename(filename)) return;
                if (getRuntimeConfig().processingMode === 'backend') {
                    // ipworker owns thumbnails entirely in this mode (queued
                    // automatically by the upload finalize call, same as its
                    // other steps) -- don't claim the lease client-side just to
                    // no-op, which would otherwise leave it held (and ipworker
                    // locked out) until it naturally expires.
                    return;
                }
                const task: Promise<void> = (async () => {
                    let claim: { claimed?: boolean; leaseId?: string; processingRevision?: string; processingFence?: string; thumbnailUploadUrl?: string } | null;
                    try {
                        // blobName: the blob THIS file's bytes actually landed on
                        // (from its own /upload/init response), echoed the same way
                        // finalize does -- see the matching comment there. Without
                        // it, the backend re-derives the thumbnail-upload blob from
                        // the shared (user, filename) row, which a same-named file
                        // uploaded around the same time can have already moved on,
                        // pointing this direct thumbnail PUT at a different photo's
                        // (already correct) thumbnail blob and silently corrupting it.
                        claim = await runGatedProcessingCall(() => postUpload('/upload/processing/claim', { filename, steps: ['thumbnail'], blobName }));
                    } catch {
                        return;
                    }
                    if (!claim?.claimed) return;
                    const processingStartedAt = performance.now();
                    // Same reasoning as the drain-loop path above: a successful
                    // /upload/client-processing call already releases the lease
                    // server-side, so the explicit /release in `finally` below is
                    // only needed when that report never went out.
                    let leaseReleasedByReport = false;
                    try {
                        // Unlike the drain-loop path above, this always runs on a
                        // file finalizeUploadedFile just uploaded moments ago --
                        // the backend cannot have a cached converted preview yet,
                        // so skip straight to runBrowserProcessing's own
                        // client-side embedded-preview fallback instead of a
                        // guaranteed-to-fail round trip (see
                        // freshlyUploadedFilenamesRef's comment).
                        const convertedPreview: Blob | undefined = undefined;
                        // requestedSteps restricts this call to actually computing just
                        // 'thumbnail' -- this claim only ever asked for 'thumbnail'
                        // (see /upload/processing/claim above), so there is no point
                        // running (and discarding) OCR/face/ai_vision/exif/map here;
                        // the drain loop's own pass picks those up later for real. This
                        // used to run the full pipeline and filter the result down to
                        // 'thumbnail' afterward, which both wasted real inference time
                        // (tesseract/CLIP/face models, tens of seconds combined) and
                        // fed the bug described where the resulting thumbnail-only
                        // report made the backend think every other step had been
                        // checked and found nothing (see claimedSteps below).
                        const kickoffRequestedSteps = new Set(['thumbnail']);
                        const result = await runBrowserProcessing(
                            file,
                            `browser-${filename}`,
                            processingStartedAt,
                            browserAiModelStateRef.current as Parameters<BrowserProcessingRuntime['runBrowserProcessing']>[3],
                            { clientProcessing: {}, clientProcessingReport: [] },
                            { thumbnailRotationDegrees: 0, faceRotationDegrees: 0, convertedPreview, requestedSteps: kickoffRequestedSteps },
                        );
                        const filteredResult = filterBrowserProcessingResult(result, kickoffRequestedSteps);
                        let thumbnailAlreadyUploaded = false;
                        if (filteredResult?.clientProcessing?.thumbnail) {
                            try {
                                thumbnailAlreadyUploaded = await uploadBrowserThumbnailDirectly(
                                    filename,
                                    filteredResult,
                                    String(claim?.thumbnailUploadUrl || ''),
                                );
                            } catch (thumbnailErr) {
                                console.warn(`Direct thumbnail upload failed for ${filename}.`, thumbnailErr);
                                delete filteredResult.clientProcessing.thumbnail;
                                // Without this, clientProcessingReport still carries the
                                // canvas-render step's earlier 'done' entry (that step did
                                // succeed -- only the network upload failed), so the backend
                                // would trust a stale "done" and never learn the blob never
                                // landed. See the sibling report-correction above.
                                filteredResult.clientProcessingReport = [
                                    ...(Array.isArray(filteredResult.clientProcessingReport) ? filteredResult.clientProcessingReport : []),
                                    {
                                        clientAssetId: `browser-${filename}`,
                                        step: 'thumbnail',
                                        status: 'failed',
                                        reason: 'direct_thumbnail_upload_failed',
                                        durationMs: Math.max(0, Math.round(performance.now() - processingStartedAt)),
                                        runtime: 'browser-processing-scheduler',
                                    },
                                ];
                            }
                        }
                        await postClientProcessingGated({
                            filename,
                            processingRevision: claim?.processingRevision, processingFence: claim?.processingFence, leaseId: claim?.leaseId,
                            clientProcessingSchemaVersion: CLIENT_PROCESSING_SCHEMA_VERSION,
                            clientProcessing: filteredResult.clientProcessing,
                            clientProcessingReport: filteredResult.clientProcessingReport,
                            clientAssetId: `browser-${filename}`,
                            uploadId: `browser-${filename}`,
                            thumbnailAlreadyUploaded,
                            // Tells the backend this report only ever covered 'thumbnail'
                            // -- without this it can't distinguish "we checked every
                            // other step and found nothing" from "we only checked
                            // thumbnail," and used to permanently mark every other step
                            // no_data the moment this landed (see
                            // _apply_client_report_statuses in storage_utils.py).
                            claimedSteps: Array.from(kickoffRequestedSteps),
                        });
                        leaseReleasedByReport = true;
                    } catch (err) {
                        console.warn(`Parallel thumbnail generation failed for ${filename}.`, err);
                    } finally {
                        if (!leaseReleasedByReport) {
                            await postUpload('/upload/processing/release', { filename, leaseId: claim?.leaseId || '', processingFence: claim?.processingFence }).catch(() => undefined);
                        }
                    }
                })();
                parallelThumbnailTasks.add(task);
                void task.finally(() => parallelThumbnailTasks.delete(task));
            };

            let failedPreviewCount = 0;

            // Set once IndexedDB itself turns out to be unopenable this run (seen
            // on Safari/iOS as a raw "unable to open database file" DOMException --
            // the browser's own IDB backing store, nothing this app wrote). Once
            // that happens it stays broken for the rest of the run, so later files
            // skip straight to the "missing cached file" path below instead of each
            // repeating the same doomed idbGet call and surfacing that cryptic
            // native error one file at a time.
            let idbUnavailable = false;

            // Shared by the worker's own catch (staging/commit failures) and
            // finalizeUploadedFile's catch (finalize failures) below -- both
            // need to report a file as failed the same way, just from
            // different points in the (now-decoupled) per-file pipeline.
            const markFileFailed = async (fileMeta: PersistedUploadFile, resolvedFile: File | null, err: unknown) => {
                if (isUnsupportedFileTypeError(err)) {
                    // The server rejects this extension on every attempt, so a
                    // retry can't help: settle the wave item and drop the file
                    // from the session instead of leaving it failed and retried.
                    totalUnsupported += 1;
                    waveShadowFileOutcomes.set(fileMeta.key, { status: 'failed', skippedDuplicate: false });
                    void resolveWaveShadowFile(session, { ...fileMeta, status: 'failed' });
                    await releaseCachedUploadFile(fileMeta.key);
                    removePersistedFile(fileMeta.key);
                    return;
                }
                totalFailed += 1;
                let previewDataUrl: string | undefined;
                if (resolvedFile && failedPreviewCount < MAX_FAILED_FILE_PREVIEWS) {
                    failedPreviewCount += 1;
                    try {
                        const thumb = await createBrowserThumbnail(resolvedFile);
                        if (thumb?.dataUrl) {
                            previewDataUrl = thumb.dataUrl;
                        }
                    } catch {
                        // Best-effort only (e.g. RAW formats have no client-side
                        // decoder) -- the failed file still shows by name.
                    }
                }
                updatePersistedFile(fileMeta.key, {
                    status: 'failed',
                    error: !uploadSourceFilesRef.current.has(fileMeta.key) && !uploadHandlesRef.current.has(fileMeta.key)
                        ? `${getUploadErrorMessage(err, 'Upload failed for this file.')} Please reselect this file to retry.`
                        : getUploadErrorMessage(err, 'Upload failed for this file.'),
                    previewDataUrl,
                });
                waveShadowFileOutcomes.set(fileMeta.key, { status: 'failed', skippedDuplicate: false });
                void resolveWaveShadowFile(session, { ...fileMeta, status: 'failed' });
                updateUploadNotification({
                    title: 'Upload in progress',
                    details: `Uploaded ${totalUploaded}/${plural(totalCount, 'file')}. Skipped duplicates: ${totalSkippedDuplicates}.`,
                    progress: {
                        uploadedCount: totalUploaded,
                        totalCount,
                        failedCount: totalFailed,
                        skippedDuplicateCount: totalSkippedDuplicates,
                        mbPerSecond: currentUploadRate(),
                    },
                });
            };

            // Runs in the background, NOT awaited by the worker loop below --
            // see the comment at uploadFileInChunks's return for why. Tracked in
            // pendingFinalizeTasks so runUploadSession can wait for all of them
            // to settle before deciding the session is actually complete (a file
            // isn't really done just because its lane moved on).
            const finalizeUploadedFile = async (
                file: File,
                fileMeta: PersistedUploadFile,
                controller: AbortController,
                staged: { sha256: string; uploadId: string; hashClaim: {
                    result: Promise<{ finalized: boolean; filename?: string }>;
                    settle: (result: { finalized: boolean; filename?: string }) => void;
                } },
                preparation: Promise<PreparedUpload>,
            ): Promise<void> => {
                try {
                    const prepared = await preparation;
                    // Coalesced with other lanes' just-committed files into one
                    // /upload/finalize-batch request instead of its own HTTP
                    // round trip -- see requestBatchedFinalize. No abort signal
                    // here (matches requestBatchedInit -- a batch call already
                    // in flight runs to completion rather than being torn down
                    // mid-request on Stop).
                    const completeResponse = await requestBatchedFinalize({
                        ...(waveLiveEnabled() ? await waveIdentityFor(normalized, fileMeta) : {}),
                        uploadBatchId,
                        filename: file.name,
                        uploadId: staged.uploadId,
                        totalSize: file.size,
                        contentType: file.type || 'application/octet-stream',
                        sha256: staged.sha256,
                        // The blob THIS file's blocks were actually staged
                        // against, not re-derived server-side -- when several
                        // files share an original filename (e.g. 10 photos all
                        // named "Ip_image.jpeg"), every one of their /upload/init
                        // calls writes its own reservation onto the SAME shared
                        // (user, filename) row (renaming to a unique row only
                        // happens later, inside finalize itself). Re-deriving the
                        // blob name at finalize time from that row picks up
                        // whichever file's init call happened to run last, not
                        // necessarily this one -- "Uploaded blob not found"/"size
                        // mismatch" for files that lose that race. Sending the
                        // known-correct blobName sidesteps the shared row
                        // entirely instead of trying to make the race safe.
                        blobName: fileMeta.blobName,
                        // Best-effort capture-date fallback for photos with no EXIF
                        // (e.g. downloaded from the web): the device's own file
                        // modified time, which on most pickers approximates when the
                        // photo was added to the user's library rather than "now".
                        clientLastModified: file.lastModified,
                        ...prepared,
                    });
                    const skippedDuplicate = Array.isArray(completeResponse?.duplicates) && completeResponse.duplicates.length > 0;
                    await settleStoredFile(skippedDuplicate, completeResponse?.filename || fileMeta.name, {
                        waveResolution: completeResponse?.waveResolution,
                        kickThumbnail: !prepared.clientProcessing?.thumbnail,
                        thumbnail: preparedThumbnail(prepared),
                    });
                } catch (err) {
                    if (activeUploadHashClaimsRef.current.get(staged.sha256) === staged.hashClaim) {
                        activeUploadHashClaimsRef.current.delete(staged.sha256);
                        staged.hashClaim.settle({ finalized: false });
                    }
                    // Retry a failed identity through the backend rather than
                    // treating a matching local cache entry as authoritative.
                    if (knownHashesRef.current.get(staged.sha256) === file.name) {
                        knownHashesRef.current.delete(staged.sha256);
                    }
                    if (uploadStopRequestedRef.current || isUploadStoppedError(err)) {
                        // A deliberate Stop, not a real failure -- leave the file
                        // at whatever status it already had ('finalizing', set
                        // by onFinalizeStarted below) so a future resume retries
                        // it naturally (its already-committed blocks are still
                        // persisted via onBlockCommitted, so resume won't
                        // re-stage them, just re-attempt finalize).
                        return;
                    }
                    // Out of retries without a definitive "no" (503s, lost
                    // replies): the server may have stored the photo and only
                    // failed to bind it to the wave. Ask before calling it failed.
                    const stored = waveLiveEnabled() && isRetriableUploadError(err)
                        ? await reportFailedWaveFile(session, fileMeta) : null;
                    if (stored) {
                        await settleStoredFile(stored.outcome === 'duplicate', stored.filename, { alreadyResolved: true });
                        return;
                    }
                    await markFileFailed(fileMeta, file, err);
                } finally {
                    uploadAbortControllersRef.current.delete(controller);
                }

                // Everything a stored file needs once the server holds it: from a
                // finalize reply, or from the server adopting it after the
                // finalize reply was lost (alreadyResolved: the report itself
                // resolved the wave item).
                async function settleStoredFile(skippedDuplicate: boolean, waveAcceptedFilename: string,
                    { waveResolution, alreadyResolved = false, kickThumbnail = false, thumbnail }: {
                        waveResolution?: { sessionId: string; itemId: string; manifestRevision: string; state: string };
                        alreadyResolved?: boolean; kickThumbnail?: boolean; thumbnail?: Blob;
                    } = {}): Promise<void> {
                    totalUploaded += 1;
                    if (skippedDuplicate) {
                        totalSkippedDuplicates += 1;
                    }
                    updatePersistedFile(fileMeta.key, {
                        status: 'done',
                        uploadedBytes: fileMeta.size,
                        skippedDuplicate,
                        error: undefined,
                    });
                    knownHashesRef.current.set(staged.sha256, waveAcceptedFilename);
                    if (activeUploadHashClaimsRef.current.get(staged.sha256) === staged.hashClaim) {
                        activeUploadHashClaimsRef.current.delete(staged.sha256);
                        staged.hashClaim.settle({ finalized: true, filename: waveAcceptedFilename });
                    }
                    waveShadowFileOutcomes.set(fileMeta.key, { status: 'done', skippedDuplicate, waveAcceptedFilename });
                    updatePersistedFile(fileMeta.key, { waveAcceptedFilename });
                    const settledFile = { ...fileMeta, status: 'done' as const, skippedDuplicate, waveAcceptedFilename };
                    if (waveResolution) {
                        void acknowledgeWaveFinalizedFile(session, settledFile, waveResolution);
                    } else if (!alreadyResolved) {
                        void resolveWaveShadowFile(session, settledFile);
                    }
                    if (!skippedDuplicate) {
                        if (stripPhotos.length < 6) stripPhotos.push(waveAcceptedFilename);
                        freshlyUploadedFilenamesRef.current.add(fileMeta.name);
                        showJustUploaded(waveAcceptedFilename, file, thumbnail);
                        if (kickThumbnail) kickOffThumbnailForFile(file, fileMeta.name, fileMeta.blobName);
                    }
                    // Source bytes must outlive the checkpoint that marks them
                    // done (see releaseCachedUploadFile), so this checkpoint
                    // entry is only dropped AFTER that checkpoint+IDB cleanup
                    // has happened, not before.
                    await releaseCachedUploadFile(fileMeta.key);
                    removePersistedFile(fileMeta.key);
                    updateUploadNotification({
                        title: 'Upload in progress',
                        details: `Uploaded ${totalUploaded}/${plural(totalCount, 'file')}. Skipped duplicates: ${totalSkippedDuplicates}.`,
                        progress: {
                            uploadedCount: totalUploaded,
                            totalCount,
                            failedCount: totalFailed,
                            skippedDuplicateCount: totalSkippedDuplicates,
                            mbPerSecond: currentUploadRate(),
                        },
                    });
                }
            };

            let nextFileIndex = 0;
            const workerLoop = async (counted: { value: boolean }) => {
                let holdStartedAt: number | null = null;
                while (true) {
                    if (uploadStopRequestedRef.current || uploadDrainRequestedRef.current) {
                        return;
                    }
                    // The controller lowered the lane count: this loop ends after its current file.
                    // The count drops here, not when the promise settles: workers that all check in the
                    // same tick would each still see the old count and every one would stop.
                    if (lanesActive && liveWorkers > uploadLaneController.lanes()) {
                        counted.value = false;
                        liveWorkers -= 1;
                        return;
                    }
                    if (awaitingPreparation.size >= MAX_FILES_AWAITING_PREPARATION) {
                        holdStartedAt ??= Date.now();
                        await Promise.race([
                            Promise.race(Array.from(awaitingPreparation)),
                            new Promise((resolve) => { setTimeout(resolve, PREPARATION_RECHECK_MS); }),
                        ]);
                        continue;
                    }
                    if (holdStartedAt !== null) {
                        // Why a lane sat idle: the preparation backlog was full.
                        perf.recordSpan('upload.lane.wait.backlog_hold', Date.now() - holdStartedAt, { n: awaitingPreparation.size });
                        holdStartedAt = null;
                    }
                    const currentIndex = nextFileIndex;
                    nextFileIndex += 1;
                    if (currentIndex >= pendingFiles.length) {
                        return;
                    }

                    const fileMeta = pendingFiles[currentIndex];
                    refillWaveAdmission(currentIndex + 1);
                    updatePersistedFile(fileMeta.key, { status: 'uploading', error: undefined });
                    let resolvedFileForFailurePreview: File | null = null;

                    try {
                        const sourceFile = uploadSourceFilesRef.current.get(fileMeta.key);
                        let file: File | null = sourceFile || null;
                        if (!file) {
                            // Prefer the in-memory handle over a round trip
                            // through IndexedDB when this tab still has it
                            // (e.g. resuming right after a Stop, not a
                            // reload) -- only one of a handle or a cached
                            // blob will exist per key, so a single idbGet
                            // covers the reload case either way.
                            const handleFromMemory = uploadHandlesRef.current.get(fileMeta.key);
                            if (handleFromMemory) {
                                file = await resolveFileFromHandle(handleFromMemory);
                            } else if (!idbUnavailable) {
                                // A broken IDB backing store (see idbUnavailable
                                // above) is treated the same as "no cached blob
                                // found" -- falls through to the existing, actionable
                                // "Missing cached file... reselect" error below
                                // instead of surfacing the browser's raw message.
                                const cached = await idbGet(fileMeta.key).catch(() => {
                                    idbUnavailable = true;
                                    return null;
                                });
                                if (cached && isFileSystemFileHandle(cached)) {
                                    file = await resolveFileFromHandle(cached);
                                } else if (cached) {
                                    file = new File([cached], fileMeta.name, { type: fileMeta.type, lastModified: fileMeta.lastModified });
                                }
                            }
                        }
                        if (!file) {
                            throw new Error(`Missing cached file for ${fileMeta.name}. Please reselect this file.`);
                        }
                        // Reassigned to a non-null const: `file` is a `let`
                        // (needed above to accumulate it from several
                        // possible sources), so TS can't carry the null
                        // check's narrowing into the onFinalizeStarted
                        // closure below.
                        const resolvedFile = file;
                        resolvedFileForFailurePreview = resolvedFile;
                        const controller = new AbortController();
                        uploadAbortControllersRef.current.add(controller);
                        const chunkSizeBytes = fileMeta.chunkSizeBytes || uploadProfile.chunkSizeBytes;
                        let staged: Awaited<ReturnType<typeof uploadFileInChunks>>;
                        // updatePersistedFile below replaces the individual file record
                        // with the freshly-minted blobName -- it never mutates
                        // this `fileMeta` (a plain object pulled from `pendingFiles`), so
                        // `fileMeta.blobName` stays stale (usually undefined, for a fresh
                        // upload) for the rest of this closure. Both finalizeUploadedFile's
                        // own blobName echo and kickOffThumbnailForFile's (see their
                        // matching comments) need the real value, not this stale one.
                        let resolvedBlobName = fileMeta.blobName;
                        let preparation: Promise<PreparedUpload> = Promise.resolve({});
                        try {
                            staged = await uploadFileInChunks(resolvedFile, {
                                // Resumed files bypass requestBatchedInit's identity
                                // lookup (postInitWithRetry is called directly), so
                                // derive their already-registered binding here. This
                                // also admits the file if it was added after the bulk
                                // pass. Fresh files resolve through flushInitBatch.
                                waveAdmission: waveLiveEnabled() && fileMeta.uploadId
                                    ? (await registerWaveItemsBatch(normalized, [fileMeta])).get(fileMeta.key)
                                    : undefined,
                                fileMeta, session: normalized,
                                startByte: fileMeta.uploadedBytes,
                                existingUploadId: fileMeta.uploadId,
                                existingBlockIds: fileMeta.blockIds,
                                existingBlobName: fileMeta.blobName,
                                onUploadInitialized: (uploadId, blobName, sha256, targets) => {
                                    resolvedBlobName = blobName;
                                    updatePersistedFile(fileMeta.key, { uploadId, blobName });
                                    // Photos are prepared in flight too (preview <=1.5MB
                                    // and <=2048px, thumbnail, metadata packet, EXIF), in
                                    // every processing mode: tiles show at upload time and
                                    // vision reads the preview instead of downloading the
                                    // original. kickOffThumbnailForFile is no substitute --
                                    // it does nothing in 'backend' mode, which left every
                                    // photo waiting for vision (2026-11-10). A failed
                                    // preparation still falls back to the backend.
                                    preparation = getRuntimeConfig().browserUploadPreparation || isVideoFilename(resolvedFile.name)
                                        ? uploadPreparation.start(resolvedFile, sha256,
                                            {...targets, uploadPreparationEnabled: !!targets.uploadPreparationEnabled}, controller.signal)
                                        : Promise.resolve({});
                                    if (getRuntimeConfig().browserUploadPreparation || isVideoFilename(resolvedFile.name)) {
                                        const started = preparation.then(() => undefined, () => undefined);
                                        awaitingPreparation.add(started);
                                        void started.then(() => awaitingPreparation.delete(started));
                                    }
                                },
                                onChunkCommitted: (bytesReceived) => {
                                    const previousBytes = lastCommittedBytesByFile.get(fileMeta.key) || 0;
                                    transferredBytesThisRun += Math.max(0, bytesReceived - previousBytes);
                                    lastCommittedBytesByFile.set(fileMeta.key, bytesReceived);
                                    recordRateSample();
                                    updatePersistedFile(fileMeta.key, { uploadedBytes: bytesReceived });
                                },
                                onBlockCommitted: (blockIds, nextChunkSizeBytes) => {
                                    updatePersistedFile(fileMeta.key, { blockIds, chunkSizeBytes: nextChunkSizeBytes });
                                },
                                onFinalizeStarted: () => {
                                    updatePersistedFile(fileMeta.key, { status: 'finalizing', uploadedBytes: resolvedFile.size });
                                },
                                onInitLatencyMs: (ms) => {
                                    // One-shot: only the first file across all
                                    // active lanes to reach this point acts on
                                    // it (subsequent calls are no-ops via the
                                    // guard). Re-derives fileParallelism from
                                    // this file's real, now-past-warm-up
                                    // latency instead of the pre-upload guess,
                                    // and grows the running worker pool if it
                                    // turns out higher -- see laneBudget above.
                                    if (laneReevaluationDone) {
                                        return;
                                    }
                                    laneReevaluationDone = true;
                                    const remaining = pendingFiles.slice(nextFileIndex).map((f) => ({ size: f.size }));
                                    if (remaining.length === 0) {
                                        return;
                                    }
                                    const freshProfile = getAdaptiveUploadProfile(remaining, { measuredRttMs: ms });
                                    const newLaneCount = Math.min(freshProfile.fileParallelism, pendingFiles.length);
                                    if (dynamicLanes) {
                                        // The measured latency can lift the starting count; the
                                        // controller then carries on from it.
                                        uploadLaneController.raiseTo(newLaneCount);
                                    } else if (newLaneCount > laneBudget) {
                                        const added = newLaneCount - laneBudget;
                                        laneBudget = newLaneCount;
                                        spawnWorkers(added);
                                    }
                                },
                                signal: controller.signal,
                                chunkSizeBytes,
                                blockConcurrency: currentBlockConcurrency(),
                                precomputedSha256: uploadPrecomputedHashesRef.current.get(fileMeta.key),
                            });
                        } catch (err) {
                            controller.abort();
                            // Ownership of removing this controller from
                            // uploadAbortControllersRef passes to whichever path
                            // runs next (the inline duplicate branch, or
                            // finalizeUploadedFile's own finally) -- but neither
                            // of those runs if staging/commit itself throws, so
                            // this is the one path that must clean it up itself.
                            uploadAbortControllersRef.current.delete(controller);
                            throw err;
                        }

                        if (staged.skippedDuplicate) {
                            // No network work left for this file at all (the
                            // client-side known-hash check short-circuited
                            // before init/stage/finalize) -- mark it done inline,
                            // then release the cache after a durable checkpoint.
                            uploadAbortControllersRef.current.delete(controller);
                            totalUploaded += 1;
                            totalSkippedDuplicates += 1;
                            const waveAcceptedFilename = staged.filename;
                            waveShadowFileOutcomes.set(fileMeta.key, { status: 'done', skippedDuplicate: true, waveAcceptedFilename });
                            void resolveWaveShadowFile(session, { ...fileMeta, status: 'done', skippedDuplicate: true, waveAcceptedFilename });
                            updatePersistedFile(fileMeta.key, {
                                waveAcceptedFilename,
                                status: 'done',
                                uploadedBytes: fileMeta.size,
                                skippedDuplicate: true,
                                error: undefined,
                            });
                            // Dropped only AFTER releaseCachedUploadFile's checkpoint
                            // +IDB cleanup, same reasoning as the non-duplicate path above.
                            const cleanupTask = releaseCachedUploadFile(fileMeta.key)
                                .catch(() => undefined)
                                .finally(() => {
                                    pendingFinalizeTasks.delete(cleanupTask);
                                    removePersistedFile(fileMeta.key);
                                });
                            pendingFinalizeTasks.add(cleanupTask);
                            updateUploadNotification({
                                title: 'Upload in progress',
                                details: `Uploaded ${totalUploaded}/${plural(totalCount, 'file')}. Skipped duplicates: ${totalSkippedDuplicates}.`,
                                progress: {
                                    uploadedCount: totalUploaded,
                                    totalCount,
                                    failedCount: totalFailed,
                                    skippedDuplicateCount: totalSkippedDuplicates,
                                    mbPerSecond: currentUploadRate(),
                                },
                            });
                        } else {
                            // Bytes are committed to blob storage -- hand the
                            // slow part (register/dedup/queue via
                            // /upload/finalize) to the background and grab the
                            // next file immediately instead of idling this
                            // lane's connection budget for 20-90s+.
                            const finalizeTask = finalizeUploadedFile(resolvedFile, { ...fileMeta, blobName: resolvedBlobName }, controller, staged, preparation)
                                .finally(() => { pendingFinalizeTasks.delete(finalizeTask); });
                            pendingFinalizeTasks.add(finalizeTask);
                        }
                    } catch (err) {
                        if (uploadStopRequestedRef.current || isUploadStoppedError(err)) {
                            throw new Error(UPLOAD_STOPPED_ERROR, { cause: err });
                        }
                        await markFileFailed(fileMeta, resolvedFileForFailurePreview, err);
                    }
                }
            };

            const worker = async () => {
                liveWorkers += 1;
                const counted = { value: true };
                try {
                    await workerLoop(counted);
                } finally {
                    if (counted.value) liveWorkers -= 1;
                }
            };

            const workerPromises: Promise<void>[] = [];
            const spawnWorkers = (count: number) => {
                for (let i = 0; i < count; i += 1) {
                    workerPromises.push(worker());
                }
            };
            if (dynamicLanes) {
                // A raised count starts workers for files still waiting; a lowered one is applied by
                // workerLoop at its next file boundary.
                uploadLaneController.start(activeLaneCount, MAX_DYNAMIC_UPLOAD_LANES);
                uploadLaneController.onChange(() => {
                    if (!lanesActive) return;
                    laneBudget = uploadLaneController.lanes();
                    const waiting = pendingFiles.length - nextFileIndex;
                    spawnWorkers(Math.max(0, Math.min(uploadLaneController.lanes() - liveWorkers, waiting)));
                    perf.recordSpan('upload.lanes.target', 0, { n: uploadLaneController.lanes() });
                });
            }
            spawnWorkers(activeLaneCount);
            // Not a plain Promise.all(workerPromises): the onInitLatencyMs
            // re-evaluation above can call spawnWorkers again after this
            // starts, pushing more entries into the same array once the lane
            // budget grows -- draining by index (re-checking .length each
            // iteration) picks those up too, unlike a Promise.all snapshot
            // taken at call time.
            //
            // Each await is individually try/caught (rather than letting a
            // rejection break out of the loop) because a Stop rejects every
            // lane's worker() at once -- breaking out on the first one would
            // leave the rest of workerPromises un-awaited, and their later
            // rejections would surface as uncaught "upload_stopped_by_user"
            // errors instead of being handled below.
            let firstWorkerError: unknown;
            for (let i = 0; i < workerPromises.length; i += 1) {
                try {
                    await workerPromises[i];
                } catch (err) {
                    if (firstWorkerError === undefined) {
                        firstWorkerError = err;
                    }
                }
            }
            // The main pass is over: the retry pass below keeps its fixed lane count.
            lanesActive = false;
            uploadLaneController.onChange(null);
            if (firstWorkerError !== undefined) {
                throw firstWorkerError;
            }
            // Fence the last bounded look-ahead before close/cleanup. Failures
            // were already recovered per file by fail-closed init admission.
            await rollingWaveAdmission;

            // Every lane has finished transferring bytes (whether by running out
            // of files or a Stop request) -- what's left below (backend finalize
            // confirmation, possible auto-retries) is bookkeeping that can take
            // tens of seconds to minutes under load, not data transfer, so the
            // user shouldn't have to keep watching a spinner for it. Flip the
            // UI-visible "uploading" state now and let it run to completion in
            // the background; isResumingUploadRef stays true (unchanged) so this
            // function still can't run twice at once. startUpload and
            // retryPersistedUploadSession both additionally check
            // isResumingUploadRef.current now (not just `uploading`) so a new
            // selection made during this window queues via
            // queuedUploadBatchesRef the same way it would during an actively
            // transferring upload, instead of silently no-op'ing against
            // runUploadSession's own re-entrancy guard below.
            if (!uploadStopRequestedRef.current) {
                setUploading(false);
                uploadingRef.current = false;
                const stillFinalizing = pendingFinalizeTasks.size;
                // Keep controls available through both finalization and retries,
                // even when no finalization request is currently outstanding.
                setBackgroundUploadTailActive(true);
                updateUploadNotification(stillFinalizing > 0
                    ? { title: 'Upload transferred', details: `All bytes transferred. Confirming ${plural(stillFinalizing, 'file')} in the background.` }
                    : uploadedNotice());
            }

            // Lanes only stage+commit bytes now; the backend confirmation for
            // each file is still finishing in the background (see
            // finalizeUploadedFile above) -- wait for all of it before treating
            // any completion/retry/failure count below as final.
            uploadSessionStoreRef.current!.flush();
            await Promise.all(Array.from(pendingFinalizeTasks));

            // Automatically retry files that just failed, still inside this same
            // run -- their bytes are still in uploadSourceFilesRef/uploadHandlesRef
            // right now (only cleared in the `finally` below), which is exactly
            // what the *manual* Retry banner usually can't rely on, since by the
            // time a user clicks it this cleanup has long since run. This turns
            // most transient failures (a flaky connection, a brief 503) into a
            // non-event instead of a stuck paused session.
            let autoRetryRound = 0;
            while (autoRetryRound < AUTO_RETRY_MAX_ROUNDS && !uploadStopRequestedRef.current && !uploadDrainRequestedRef.current) {
                const latestForRetry = uploadSessionRef.current || normalized;
                const retryCandidates = latestForRetry.files.filter((retryFile) => (
                    retryFile.status === 'failed'
                    && (!options.fileKeys || options.fileKeys.has(retryFile.key))
                    && (uploadSourceFilesRef.current.has(retryFile.key) || uploadHandlesRef.current.has(retryFile.key))
                ));
                if (retryCandidates.length === 0) {
                    break;
                }
                autoRetryRound += 1;
                totalFailed -= retryCandidates.length;
                updateUploadNotification({
                    title: 'Retrying failed files',
                    details: `Automatically retrying ${plural(retryCandidates.length, 'file')} (attempt ${autoRetryRound}/${AUTO_RETRY_MAX_ROUNDS}).`,
                    progress: {
                        uploadedCount: totalUploaded,
                        totalCount,
                        failedCount: totalFailed,
                        skippedDuplicateCount: totalSkippedDuplicates,
                        mbPerSecond: currentUploadRate(),
                    },
                });
                await sleep(AUTO_RETRY_DELAY_MS);
                pendingFiles.length = 0;
                pendingFiles.push(...retryCandidates);
                nextFileIndex = 0;
                const retryLaneCount = Math.max(1, Math.min(activeLaneCount, retryCandidates.length));
                await Promise.all(Array.from({ length: retryLaneCount }, () => worker()));
                uploadSessionStoreRef.current!.flush();
                await Promise.all(Array.from(pendingFinalizeTasks));
            }

            // Deliberately NOT awaited: parallelThumbnailTasks (the browser-side
            // thumbnail claim/generate/report dance kicked off per-file above)
            // used to gate "Upload complete" and clearing the persisted session
            // on every file's client-processing report finishing -- observed at
            // 33-37s each in production, so a batch of even a handful of files
            // could leave the UI showing "uploading" long after every byte had
            // actually transferred and been finalized. Each task already cleans
            // up after itself (self-removes from the Set, releases its own
            // processing lease in a finally) and reports failures gracefully, so
            // there's nothing here that needs harvesting -- they keep running in
            // the background exactly as before, just without blocking the
            // upload-complete UI state on their completion. If a claimed lease is
            // still in flight when the tab closes, it expires naturally and
            // ipworker's already-queued fallback (see _queue_upload_processing)
            // picks up that file's thumbnail instead -- the same fallback path
            // that already handles any client-side thumbnail failure.

            // Discard owns checkpoint retirement. A late callback from this
            // generation must not clear its checkpoint or a replacement upload.
            if (uploadRunGenerationRef.current !== uploadRunGeneration
                || discardedUploadSessionIdsRef.current.has(session.id)) return;

            if (uploadStopRequestedRef.current) {
                const latest = uploadSessionRef.current || normalized;
                if (!await cleanupStoppedUpload(latest)) return;
                if (leaseExpiryError) {
                    setPendingUploadSessionLive(latest);
                    setUploadError(leaseExpiryError.message);
                    updateUploadNotification({ title: 'Upload expired', details: leaseExpiryError.message });
                    return;
                }
                await clearPersistedSession();
                setPendingUploadSessionLive(null);
                updateUploadNotification({
                    title: 'Upload stopped',
                    story: setStory({ state: 'cancelled', cancelledAt: Date.now() }),
                    details: `Stopped after uploading ${totalUploaded}/${plural(totalCount, 'file')}.`,
                    progress: {
                        uploadedCount: totalUploaded,
                        totalCount,
                        failedCount: totalFailed,
                        skippedDuplicateCount: totalSkippedDuplicates,
                        mbPerSecond: currentUploadRate(),
                    },
                });
                setUploadError(null);
                return;
            }

            const latest = uploadSessionRef.current;
            const hasPending = (latest?.files || []).some((file) => file.status !== 'done');
            if (!hasPending) {
                await clearPersistedSession();
                setPendingUploadSessionLive(null);
            }

            // A batch with leftover failures/pending files normally blocks
            // every later queued batch via pendingUploadSession (see the drain
            // effect below) -- fine for a single fresh selection, but across a
            // large wave split into many MAX_FRESH_UPLOAD_BATCH_SIZE chunks it
            // meant the first batch to hit even one unrecoverable transient
            // failure froze the entire rest of the wave with no network
            // activity, only an easy-to-miss "Upload paused" notification.
            // When more batches are already queued behind this one, demote
            // instead of blocking: drop this batch's unresolved files (their
            // names are recorded for one summary notification once the queue
            // fully drains) and clear the session so the queue keeps moving.
            // The trade-off is explicit -- those specific files need
            // reselecting rather than a one-click Retry -- because the
            // paused-session machinery (uploadSourceFilesRef/uploadHandlesRef,
            // the single localStorage checkpoint slot) is single-session and
            // would otherwise collide with the next batch's own run. The
            // last/only batch in a wave keeps the original blocking-pause
            // behavior, since there's nothing queued after it to protect.
            const hasMoreQueuedBatches = queuedUploadBatchesRef.current.length > 0;
            if ((totalFailed > 0 || hasPending) && hasMoreQueuedBatches) {
                const deferredNames = (latest?.files || [])
                    .filter((file) => file.status !== 'done')
                    .map((file) => file.name);
                waveDeferredFailuresRef.current.push(...deferredNames);
                await clearPersistedSession();
                setPendingUploadSessionLive(null);
                updateUploadNotification({
                    title: 'Batch finished, continuing wave',
                    details: `Uploaded ${totalUploaded}/${plural(totalCount, 'file')} in this batch; ${plural(deferredNames.length, 'file')} will need reselecting. Starting the next batch now.`,
                });
                setUploadError(null);
            } else if (totalFailed === 0 && !hasPending) {
                updateUploadNotification({ ...uploadedNotice(), story: setStory({ state: 'done' }) });
                setUploadError(null);
            } else {
                if (latest) {
                    setPendingUploadSessionLive(latest);
                }
                const waitingNow = (latest?.files || []).filter((file) => file.status !== 'done').length;
                const untriedNow = (latest?.files || []).filter((file) => file.status !== 'done' && file.status !== 'failed').length;
                const failedNow = waitingNow - untriedNow;
                const fmt = (n: number) => n.toLocaleString();
                // Failures are reported once nothing is left to resume; a pause with some failed files is still a pause.
                updateUploadNotification(untriedNow > 0 || (totalFailed === 0 && failedNow === 0) ? {
                    // A pause is calm: where it stopped, and nothing that reads as a problem.
                    title: 'Upload paused',
                    details: `${fmt(totalUploaded)} of ${fmt(totalCount)} added · ${fmt(untriedNow)} waiting`,
                    story: setStory({ state: 'paused', pausedAt: Date.now() }),
                } : {
                    title: `${plural(failedNow || totalFailed, 'item')} didn’t upload`,
                    details: `${fmt(totalUploaded)} of ${fmt(totalCount)} were added. The other ${fmt(failedNow || waitingNow)} need another try.`,
                    story: setStory({ state: 'failed' }),
                });
                // A plain pause is not an error; only say something when files failed.
                setUploadError(totalFailed > 0 || failedNow > 0
                    ? 'Some files failed to upload. Retry cached files or reselect missing files.'
                    : null
                );
            }

            if (totalUnsupported > 0) {
                addNotification(
                    'Some files skipped',
                    `${plural(totalUnsupported, 'file')} skipped: the server doesn't accept that file type, so they weren't retried.`,
                );
            }

            uploadEndReason = hasPending || totalFailed > 0 ? 'failed' : 'completed';
            notifyUploadComplete();
        } catch (err) {
            // Discard owns checkpoint retirement. A late callback from this
            // generation must not clear its checkpoint or a replacement upload.
            if (uploadRunGenerationRef.current !== uploadRunGeneration
                || discardedUploadSessionIdsRef.current.has(session.id)) return;
            if (uploadStopRequestedRef.current || isUploadStoppedError(err)) {
                const latest = uploadSessionRef.current || session;
                if (!await cleanupStoppedUpload(latest)) return;
                if (leaseExpiryError) {
                    setPendingUploadSessionLive(latest);
                    setUploadError(leaseExpiryError.message);
                    updateUploadNotification({ title: 'Upload expired', details: leaseExpiryError.message });
                    return;
                }
                await clearPersistedSession();
                setPendingUploadSessionLive(null);
                updateUploadNotification({
                    title: 'Upload stopped',
                    details: `Stopped after uploading ${totalUploaded}/${plural(totalCount, 'file')}.`,
                    progress: {
                        uploadedCount: totalUploaded,
                        totalCount,
                        failedCount: totalFailed,
                        skippedDuplicateCount: totalSkippedDuplicates,
                        mbPerSecond: currentUploadRate(),
                    },
                });
                setUploadError(null);
                return;
            }
            const message = getUploadErrorMessage(err, 'Upload failed unexpectedly.');
            updateUploadNotification({
                title: 'Upload failed',
                details: message,
            });
            const latest = uploadSessionRef.current;
            if (latest && discardedUploadSessionIdsRef.current.has(latest.id)) {
                await clearPersistedSession();
                setPendingUploadSessionLive(null);
            } else if (latest && latest.files.some((file) => file.status !== 'done')) {
                setPendingUploadSessionLive(latest);
            }
            setUploadError(message);
        } finally {
            clearInterval(leaseHeartbeat);
            uploadPreparation?.dispose();
            // Best-effort, fire-and-forget (see uploadWaveSync.ts) -- resolves
            // whatever this run didn't already resolve live and attempts to
            // close admitted sessions. Stop awaits its own durable closure.
            // A blocked admission stays open for retry. Built from this run's
            // record), not uploadSessionRef, which clearPersistedSession may
            // already have nulled by the time this runs on a clean finish.
            if (admissionReady && !uploadStopRequestedRef.current) {
                void Promise.allSettled(Array.from(pendingFinalizeTasks)).then(() => finalizeWaveShadowSession({
                    ...normalized,
                    files: normalized.files.map((file) => ({ ...file, ...waveShadowFileOutcomes.get(file.key) })),
                }));
            }
            void Promise.allSettled(Array.from(pendingFinalizeTasks)).then(() => batchTelemetry('end', {
                uploaded: totalUploaded - previouslyUploaded - (totalSkippedDuplicates - previouslySkipped),
                failed: totalFailed, duplicates: totalSkippedDuplicates - previouslySkipped,
                lanes: uploadProfile.fileParallelism, laneReason: uploadProfile.reason,
            }));
            uploadSessionStoreRef.current!.flush();
            const reason = discardedUploadSessionIdsRef.current.has(session.id) ? 'discarded'
                : uploadStopRequestedRef.current ? 'stopped' : uploadEndReason;
            // Include late finalize confirmations even on Stop/error, without
            // making UI cleanup wait for the snapshot request or build.
            if (reason !== 'completed' || queuedUploadBatchesRef.current.length === 0) {
                void Promise.allSettled(Array.from(pendingFinalizeTasks))
                    .then(() => requestUploadHashRefresh(reason));
            }
            if (uploadRunGenerationRef.current === uploadRunGeneration) {
                setUploading(false);
                uploadingRef.current = false;
                setBackgroundUploadTailActive(false);
                isResumingUploadRef.current = false;
                // Failed/blocked sessions still need these for Retry. The
                // IndexedDB resume cache is best effort and may be unavailable.
                if (!uploadSessionRef.current) {
                    uploadSourceFilesRef.current.clear();
                    uploadPrecomputedHashesRef.current.clear();
                    uploadHandlesRef.current.clear();
                }
                uploadAbortControllersRef.current.clear();
                uploadStopRequestedRef.current = false;
                uploadDrainRequestedRef.current = false;
                setPausingUpload(false);
                // Recompute keep-alive state now that the transfer has ended (on
                // every exit path -- success, stopped, or errored): resumes the
                // background processing pull, and releases the wake lock if there
                // is nothing left to protect.
                void startBrowserProcessing();
            }
        }
    }, [
        addNotification,
        cleanupUnfinishedUploadArtifacts,
        clearPersistedSession,
        notifyUploadComplete,
        persistSession,
        releaseCachedUploadFile,
        setPendingUploadSessionLive,
        setUploadError,
        updateNotification,
        updatePersistedFile,
        uploadFileInChunks,
    ]);

    const persistedUploadFileMatchKey = (file: { name: string; size: number; lastModified: number }) => (
        `${file.name}|${file.size}|${file.lastModified}`
    );

    const attachSelectedFilesToPendingSession = useCallback(async (
        selectedFiles: File[],
    ): Promise<{ matchedCount: number; unmatchedFiles: File[] }> => {
        const session = pendingUploadSessionRef.current || pendingUploadSession || loadPersistedSession();
        if (!session) {
            return { matchedCount: 0, unmatchedFiles: selectedFiles };
        }

        const matchedPairs: Array<{ key: string; file: File }> = [];
        const unfinishedFiles = session.files.filter((file) => file.status !== 'done');
        // `doneFiles` is now always empty: removePersistedFile drops a file's
        // checkpoint entry entirely as soon as it's done (see
        // UploadSessionStore.remove), rather than leaving it in `session.files`
        // for this fast-path lookup. Reselecting an already-uploaded file now
        // falls through to unmatchedFiles and gets queued as "new" -- it isn't
        // re-uploaded or duplicated, since the existing SHA-256 known-hash
        // check (before /upload/init) and the backend's own finalize-time
        // duplicate detection both still catch it; it just pays a redundant
        // local hash/read instead of being skipped here. Not worth a parallel
        // structure that would reintroduce the same "scales with wave size"
        // problem removePersistedFile exists to avoid.
        const doneFiles = session.files.filter((file) => file.status === 'done');
        const unmatchedFiles: File[] = [];

        // Indexed by (name, size, lastModified) so each selected file
        // resolves in O(1) instead of a linear scan over every unfinished
        // file. With a large paused session (thousands of files from an
        // interrupted big-batch upload), the old selectedFiles.length x
        // unfinishedFiles.length nested scan ran fully synchronously with no
        // await inside -- for a big-enough paused session it blocked the
        // main thread long enough to look like the picker itself had hung
        // after clicking Add. A bucket (not a single value) per key because
        // multiple unfinished files can legitimately share the same name,
        // size, and lastModified.
        const unfinishedByKey = new Map<string, PersistedUploadFile[]>();
        for (const candidate of unfinishedFiles) {
            const key = persistedUploadFileMatchKey(candidate);
            const bucket = unfinishedByKey.get(key);
            if (bucket) {
                bucket.push(candidate);
            } else {
                unfinishedByKey.set(key, [candidate]);
            }
        }
        const doneKeys = new Set(doneFiles.map(persistedUploadFileMatchKey));

        // Fast, synchronous matching pass only -- no IndexedDB writes here.
        // uploadSourceFilesRef is set immediately per match, which is all
        // retryPersistedUploadSession actually needs to proceed; the blob
        // persistence below is a slower best-effort extra, done afterward.
        for (const file of selectedFiles) {
            const bucket = unfinishedByKey.get(persistedUploadFileMatchKey(file));
            const meta = bucket?.shift();
            if (meta) {
                uploadSourceFilesRef.current.set(meta.key, file);
                matchedPairs.push({ key: meta.key, file });
                updatePersistedFile(meta.key, { status: 'pending', error: undefined });
                continue;
            }
            // Already uploaded under this session -- nothing to do (and not a
            // "new" file either, so it shouldn't be handed to startUpload).
            if (doneKeys.has(persistedUploadFileMatchKey(file))) {
                continue;
            }
            // Not part of this paused session at all -- e.g. the user
            // reselected a broader folder than their original pick. The
            // caller starts these as their own fresh batch instead of
            // silently dropping them (see handleUploadSelection).
            unmatchedFiles.push(file);
        }

        // Writing every matched file's full bytes into IndexedDB -- same
        // hazard cacheUploadFilesForResume guards against, and this is
        // exactly the path a retry of a batch that failed for that reason
        // hits (reselecting the SAME large batch always matches here, not
        // startUpload). Previously this ran sequentially and unthrottled,
        // both slow (one open/write/close IndexedDB cycle at a time for
        // potentially 1000+ files -- looks hung) and uncapped in total bytes
        // (the actual crash risk). Throttled + budget-capped the same way,
        // and NOT awaited -- uploadSourceFilesRef above already lets the
        // upload proceed without waiting for this.
        void (async () => {
            const budgetBytes = await getResumeCacheBudgetBytes();
            let cachedBytes = 0;
            let cursor = 0;
            const worker = async () => {
                while (true) {
                    const index = cursor;
                    cursor += 1;
                    if (index >= matchedPairs.length) {
                        return;
                    }
                    if (cachedBytes >= budgetBytes) {
                        continue;
                    }
                    const { key, file } = matchedPairs[index];
                    try {
                        await idbPut(key, file);
                        cachedBytes += file.size;
                    } catch {
                        // The in-memory File reference still allows retry in this tab.
                    }
                }
            };
            await Promise.all(Array.from(
                { length: Math.min(IDB_RESUME_CACHE_CONCURRENCY, matchedPairs.length) },
                () => worker(),
            ));
        })();

        const matchedCount = matchedPairs.length;
        const latest = uploadSessionRef.current || session;
        persistSession(latest);
        setPendingUploadSessionLive(uploadSessionRef.current);
        return { matchedCount, unmatchedFiles };
    }, [loadPersistedSession, pendingUploadSession, persistSession, setPendingUploadSessionLive, updatePersistedFile]);

    const retryPersistedUploadSession = useCallback(async (sessionId?: string, scope?: 'resume' | 'failed') => {
        let session = pendingUploadSessionRef.current || pendingUploadSession || loadPersistedSession();
        // A notice may name any session of this checkpoint's retry chain (an
        // abandoned sibling retry included), not only the newest one.
        if (sessionId && sessionId !== session?.id && sessionId !== (session?.waveOperationId || session?.id)
            && !(session?.waveOperationId && sameWaveLineage(sessionId, session.waveOperationId, session.waveScope || ''))) {
            addNotification('Reselect unfinished files', 'The retry checkpoint for this upload is unavailable on this device. Use Upload to select the unfinished files again.');
            return;
        }
        // isResumingUploadRef, not just `uploading`: runUploadSession now flips
        // `uploading` false as soon as bytes finish transferring, while its own
        // background finalize/retry tail (guarded by isResumingUploadRef) can
        // still be running -- calling runUploadSession again here while that's
        // true would just silently no-op against its own re-entrancy guard.
        if (!session || uploading || isResumingUploadRef.current || uploadDiscardInProgressRef.current
            || retryInFlightRef.current) {
            return;
        }
        // One retry at a time. The cache check below can take seconds, and every
        // click that slipped past the guards above used to open its own linked
        // server session; only one of them could run, the rest expired unused.
        retryInFlightRef.current = true;
        setRetryingUpload(true);
        try {
            // Resume and Retry are different asks: Resume carries on with what was never tried (a pause),
            // Retry goes back only to what failed. Failed files stay out of a resume; they are offered
            // once the upload has finished.
            const waitingFiles = session.files.filter((file) => file.status !== 'done' && file.status !== 'failed');
            const failedFiles = session.files.filter((file) => file.status === 'failed');
            const unfinishedFiles = scope === 'failed' || (scope !== 'resume' && waitingFiles.length === 0) || waitingFiles.length === 0
                ? failedFiles : waitingFiles;
            // Throttled the same way as cacheUploadFilesForResume: an unfinished
            // batch of 1000+ files, most missing from uploadSourceFilesRef after a
            // reload, used to fire that many simultaneous idbGet calls via a bare
            // Promise.all -- the same IndexedDB-connection burst iOS Safari can't
            // handle, just on the read side this time.
            const cacheChecks: Array<{ file: PersistedUploadFile; hasCachedBlob: boolean }> = new Array(unfinishedFiles.length);
            let cacheCheckCursor = 0;
            const cacheCheckWorker = async () => {
                while (true) {
                    const index = cacheCheckCursor;
                    cacheCheckCursor += 1;
                    if (index >= unfinishedFiles.length) {
                        return;
                    }
                    const file = unfinishedFiles[index];
                    const hasCachedBlob = uploadSourceFilesRef.current.has(file.key)
                        || uploadHandlesRef.current.has(file.key)
                        || Boolean(await idbGet(file.key).catch(() => null));
                    cacheChecks[index] = { file, hasCachedBlob };
                }
            };
            await Promise.all(Array.from(
                { length: Math.min(IDB_RESUME_CACHE_CONCURRENCY, unfinishedFiles.length) },
                () => cacheCheckWorker(),
            ));
            const missingCachedFiles = cacheChecks.filter((item) => !item.hasCachedBlob).map((item) => item.file);
            const retryableFiles = cacheChecks.filter((item) => item.hasCachedBlob).map((item) => item.file);
            if (retryableFiles.length === 0) {
                addNotification('Reselect files', `${plural(missingCachedFiles.length, 'file')} need to be selected again before retry.`);
                setUploadError('Upload files are no longer cached. Use Upload to reselect those files, then retry.');
                return;
            }
            if (missingCachedFiles.length > 0) {
                addNotification('Partial retry', `${plural(retryableFiles.length, 'cached file')} will retry. Still to reselect: ${plural(missingCachedFiles.length, 'file')}.`);
            }
            // The authoritative cap. Every caller of retryPersistedUploadSession --
            // the mount-effect auto-resume, the manual Retry button, and any other
            // path that resumes a paused session -- funnels through here, so none
            // of them need their own gating: a manual click is just as capable of
            // refreshing the backend's finalize lease and blocking Discard forever
            // as the automatic path was. Checked here, right
            // before the call that actually touches the server, so a session that
            // never got this far (missing cache, already uploading) never spends
            // one of its attempts. claimUploadRetryAttempt checks-and-increments
            // atomically (via navigator.locks where available) so two tabs racing
            // the same stuck session can't both slip through on the same count.
            if (!await claimUploadRetryAttempt(localStorage, session.id)) {
                // The attempt that just hit the cap may itself have refreshed the
                // backend's finalize lease (see claimUploadRetryAttempt's comment),
                // so Discard can keep failing with "finalization still in flight"
                // for up to ~10 more minutes even though retrying has stopped --
                // don't imply Discard will succeed right away.
                addNotification('Retry limit reached', 'This upload has been retried too many times without finishing. Use Discard to start over -- it may need a few minutes to take effect if the server is still finishing the last attempt.');
                setUploadError('This upload could not finish after multiple retries. Use Discard -- if it reports the server is still finishing, wait a few minutes and discard again.');
                return;
            }
            uploadStopRequestedRef.current = false;
            uploadDrainRequestedRef.current = false;
            const retryableKeys = new Set(retryableFiles.map((file) => file.key));
            session = retryWaveOperation(session);
            persistSession(session);
            // Open now; runUploadSession bulk-registers the retryable manifest
            // immediately before starting its workers.
            await ensureWaveShadowSessionAdmitted(session);
            await runUploadSession(session, { resumed: true, fileKeys: retryableKeys });
        } finally {
            retryInFlightRef.current = false;
            setRetryingUpload(false);
        }
    }, [addNotification, loadPersistedSession, pendingUploadSession, persistSession, runUploadSession, setUploadError, uploading]);

    const discardPersistedUploadSession = useCallback(async () => {
        if (uploading || uploadDiscardInProgressRef.current) return;
        const session = pendingUploadSessionRef.current || pendingUploadSession || uploadSessionRef.current || loadPersistedSession();
        uploadDiscardInProgressRef.current = true;
        if (session) {
            discardedUploadSessionIdsRef.current.add(session.id);
            if (discardedUploadSessionIdsRef.current.size > 20) {
                discardedUploadSessionIdsRef.current = new Set(Array.from(discardedUploadSessionIdsRef.current).slice(-10));
            }
            // Keep the retry/discard checkpoint and new-upload guard until the
            // server confirms closure. A refresh can safely retry this work.
            setPendingUploadSessionLive(session);
        }
        uploadRunGenerationRef.current += 1;
        isResumingUploadRef.current = false;
        setBackgroundUploadTailActive(false);
        setUploading(false);
        uploadingRef.current = false;
        uploadStartInProgressRef.current = false;
        uploadStopRequestedRef.current = true;
        uploadRetryStopRef.current.abort();
        uploadAbortControllersRef.current.forEach((controller) => controller.abort());
        uploadAbortControllersRef.current.clear();
        if (session) quiesceWaveShadowSession(session);
        try {
            if (session) {
                addNotification('Discarding upload', 'Closing the unfinished upload before starting another.');
                try {
                    // Clean incomplete artifacts while the intake barrier still
                    // protects finalized metadata from newly released Vision work.
                    await cleanupUnfinishedUploadArtifacts(session);
                    await discardWaveShadowSession(session);
                } catch (error) {
                    if (!isSessionRejectedError(error)) throw error;
                    // The session is dead, so the server can't confirm closure
                    // from here. Drop the local checkpoint rather than leave the
                    // banner blocking every new upload; the server expires the
                    // abandoned reservations on its own.
                    addNotification('Signed out of this upload', 'Your session expired, so the paused upload was cleared on this device. Sign in again to upload.');
                }
            }
            uploadSourceFilesRef.current.clear();
            uploadPrecomputedHashesRef.current.clear();
            uploadHandlesRef.current.clear();
            await clearPersistedSession();
            setPendingUploadSessionLive(null);
            uploadStopRequestedRef.current = false;
            void requestUploadHashRefresh('discarded');
            setUploadError(null);
            setUploadQueueDrainSignal((signal) => signal + 1);
            if (!session || !markUploadCancelled(session.id)) addNotification('Upload discarded', 'Paused upload files were removed.');
        } catch (error) {
            if (session) discardedUploadSessionIdsRef.current.delete(session.id);
            const message = getUploadErrorMessage(error, 'Upload discard could not finish. Retry Discard.');
            // This specific backend Conflict (wave_settlement.py's abandon())
            // means the server is still holding a finalize lease from the last
            // retry attempt -- it's a temporary, self-clearing wait, not a
            // broken state. Surface it as such instead of a generic failure,
            // so the user doesn't read "failed" and assume something is wrong
            // or needs a different action.
            if (FINALIZATION_STILL_IN_FLIGHT_PATTERN.test(message)) {
                setUploadError('The server is still finishing a previous attempt. This clears on its own within a few minutes -- wait, then Discard again.');
                addNotification('Still finishing on the server', 'A previous retry is still being processed server-side. Wait a few minutes, then try Discard again.');
            } else {
                setUploadError(message);
                addNotification('Upload discard failed', message);
            }
        } finally {
            uploadDiscardInProgressRef.current = false;
        }
    }, [addNotification, cleanupUnfinishedUploadArtifacts, clearPersistedSession, loadPersistedSession, markUploadCancelled, pendingUploadSession, setPendingUploadSessionLive, setUploadError, uploading]);

    const stopActiveUpload = useCallback(() => {
        if (!uploading && !isResumingUploadRef.current && !uploadStartInProgressRef.current) {
            return;
        }
        uploadStopRequestedRef.current = true;
        if (uploadSessionRef.current) quiesceWaveShadowSession(uploadSessionRef.current);
        uploadRetryStopRef.current.abort();
        uploadStartInProgressRef.current = false;
        setUploading(false);
        uploadingRef.current=false;
        setBackgroundUploadTailActive(isResumingUploadRef.current);
        uploadAbortControllersRef.current.forEach((controller) => controller.abort());
        const queuedCount = queuedUploadBatchesRef.current.reduce((sum, batch) => sum + batch.length, 0);
        queuedUploadBatchesRef.current.forEach(files => { void cancelQueuedWaveSelection(files).catch(() => undefined); });
        queuedUploadBatchesRef.current = [];
        setQueuedUploadFileCount(0);
        addNotification(
            'Stopping upload',
            queuedCount > 0
                ? `Cancelling active requests and cleaning up unfinished files. ${plural(queuedCount, 'queued file')} also cleared.`
                : 'Cancelling active requests and cleaning up unfinished files.',
        );
    }, [addNotification, uploading]);

    const pauseActiveUpload = useCallback(() => {
        if ((!uploading && !isResumingUploadRef.current && !uploadStartInProgressRef.current) || uploadDrainRequestedRef.current) return;
        // While files are still being checked nothing is in flight, so a plain stop loses nothing.
        if (uploadCheckProgress) { stopActiveUpload(); return; }
        uploadDrainRequestedRef.current = true;
        setPausingUpload(true);
        queuedUploadBatchesRef.current.forEach(files => { void cancelQueuedWaveSelection(files).catch(() => undefined); });
        queuedUploadBatchesRef.current = [];
        setQueuedUploadFileCount(0);
        addNotification('Pausing upload', 'Finishing the files already uploading, then pausing.');
    }, [addNotification, stopActiveUpload, uploading, uploadCheckProgress]);

    const cancelRemainingUpload = useCallback(async () => {
        const session = pendingUploadSessionRef.current || pendingUploadSession;
        if (!session) return;
        const failed = session.files.filter((file) => file.status === 'failed');
        if (failed.length === 0) {
            await discardPersistedUploadSession();
            return;
        }
        const dropped = session.files.filter((file) => file.status !== 'done' && file.status !== 'failed');
        const droppedKeys = new Set(dropped.map((file) => file.key));
        const kept = { ...session, files: session.files.filter((file) => !droppedKeys.has(file.key)) };
        persistSession(kept);
        setPendingUploadSessionLive(kept);
        dropped.forEach((file) => { uploadHandlesRef.current.delete(file.key); void releaseCachedUploadFile(file.key); });
        if (!markUploadCancelled(session.id, dropped.length)) {
            addNotification('Upload cancelled', `${plural(dropped.length, 'file')} won't be uploaded. ${plural(failed.length, 'file')} failed and can be retried.`);
        }
    }, [addNotification, discardPersistedUploadSession, markUploadCancelled, pendingUploadSession, persistSession, releaseCachedUploadFile, setPendingUploadSessionLive]);

    // Best-effort resume cache: writes each file's bytes into IndexedDB so an
    // interrupted upload can resume after a page reload (uploadSourceFilesRef
    // already covers the CURRENT tab session regardless -- this is only for
    // surviving a reload/crash). Throttled to a small worker pool instead of
    // firing every idbPut concurrently: a 1000-file batch used to open ~1000
    // simultaneous IndexedDB connections at once, exactly the kind of burst
    // that trips iOS Safari's much tighter per-tab memory/storage ceilings.
    //
    // That throttle alone wasn't enough for a large mobile batch -- see
    // CONSTRAINED_DEVICE_CACHE_BUDGET_BYTES's own comment above.
    const cacheUploadFilesForResume = async (
        session: PersistedUploadSession,
        filesToUpload: File[],
        handlesToUpload: Map<string, FileSystemFileHandle>,
    ) => {
        const budgetBytes = await getResumeCacheBudgetBytes();
        let cachedBytes = 0;
        let cursor = 0;
        const worker = async () => {
            while (true) {
                if (uploadStopRequestedRef.current) {
                    return;
                }
                const index = cursor;
                cursor += 1;
                if (index >= session.files.length) {
                    return;
                }
                const key = session.files[index].key;
                // A FileSystemFileHandle (Chrome/Edge desktop) is a few bytes,
                // not the file's content -- persist it unconditionally,
                // bypassing the blob budget entirely, since it can re-derive
                // a live File later instead of needing its bytes duplicated
                // now.
                const handle = handlesToUpload.get(key);
                if (handle) {
                    try {
                        await idbPut(key, handle);
                    } catch {
                        // Falls back to the in-memory uploadHandlesRef entry
                        // for this tab's own session -- not fatal.
                    }
                    continue;
                }
                if (cachedBytes >= budgetBytes) {
                    // Past the budget: in-memory uploadSourceFilesRef still
                    // covers this tab's own upload, this file just won't
                    // survive a reload/crash for resume purposes.
                    continue;
                }
                const file = filesToUpload[index];
                try {
                    await idbPut(key, file);
                    cachedBytes += file.size;
                } catch {
                    // Resume-after-reload won't find this file, but the
                    // in-memory File reference still covers this tab's
                    // current session -- not fatal, just less resilient.
                }
            }
        };
        await Promise.all(Array.from(
            { length: Math.min(IDB_RESUME_CACHE_CONCURRENCY, session.files.length) },
            () => worker(),
        ));
    };

    // The accept filter is only a hint: "All Files", a whole exported folder,
    // the File System Access picker and drag-and-drop all hand over sidecars
    // such as Apple Photos' .aae edit files, which the server rejects on every
    // attempt. Drop them before anything registers, fails, or gets retried.
    const dropUnsupportedUploadFiles = useCallback((files: File[]): File[] => {
        const kept = files.filter((file) => isUploadableFilename(file.name));
        const skippedFiles = files.length - kept.length;
        if (skippedFiles > 0) {
            const skippedExtensions = Array.from(new Set(
                files
                    .filter((file) => !isUploadableFilename(file.name))
                    .map((file) => (getFileExtension(file.name) ? `.${getFileExtension(file.name)}` : 'no extension')),
            ));
            const message = `Skipped ${skippedFiles.toLocaleString()} ${skippedFiles === 1 ? 'file that isn\'t a photo or video' : 'files that aren\'t photos or videos'}`
                + ` (${skippedExtensions.slice(0, 5).join(', ')}${skippedExtensions.length > 5 ? ', ...' : ''}).`;
            addNotification('Some files skipped', message);
            showToast(message, { timeout: 8000, panel: false });
        }
        return kept;
    }, [addNotification]);

    // One clear question right where the person is, not a toast plus bell entries.
    // Discard stays on the upload bar and the paused entry; Esc or Not now keeps the paused upload.
    const offerPausedUploadRef = useRef<() => void>(() => undefined);
    const offerPausedUpload = useCallback(() => offerPausedUploadRef.current(), []);

    const startUpload = useCallback(async (selectedUploadFiles: File[], handlesToUpload?: Map<File, FileSystemFileHandle>) => {
        let filesToUpload = dropUnsupportedUploadFiles(selectedUploadFiles);
        if (filesToUpload.length === 0) {
            return;
        }
        prewarmBrowserExifTool();
        if (pendingUploadSessionRef.current && !uploadDiscardInProgressRef.current && !uploadStartInProgressRef.current) {
            offerPausedUpload();
            return;
        }
        if (uploadDiscardInProgressRef.current || uploadStartInProgressRef.current) {
            const message = 'The selected files are already being prepared or uploaded.';
            addNotification('Upload already starting', message);
            // A bell-only notification is easy to miss here in particular: a
            // stuck pendingUploadSession silently blocks every subsequent
            // Upload click with no other feedback -- this is the exact "I
            // picked files and nothing happened" dead end reported live.
            showToast(message, { variant: 'error' });
            return;
        }
        // isResumingUploadRef, not just `uploading` -- see the comment on the
        // same check in retryPersistedUploadSession. Without it, a selection
        // made while a previous session's finalize/retry tail is still
        // draining in the background would fall through to a genuinely new
        // runUploadSession call that immediately no-ops (its own re-entrancy
        // guard is still held), silently dropping the files instead of
        // queueing them.
        if (uploading || isResumingUploadRef.current) {
            queuedUploadBatchesRef.current.push(filesToUpload);
            setQueuedUploadFileCount((count) => count + filesToUpload.length);
            addNotification(
                'Upload queued',
                `${plural(filesToUpload.length, 'file')} queued from another folder. They'll start automatically once the current upload finishes.`,
            );
            return;
        }

        uploadStartInProgressRef.current = true;
        uploadStopRequestedRef.current = false;
        uploadDrainRequestedRef.current = false;
        setPausingUpload(false);
        setUploading(true);
        setUploadProgress({
            uploadedCount: 0,
            totalCount: filesToUpload.length,
            failedCount: 0,
            skippedDuplicateCount: 0,
        });
        uploadingRef.current = true;
        setUploadError(null);
        const selectedCount = filesToUpload.length;
        const dedupNotificationId = addNotification(
            'Checking duplicates',
            `Hashing ${plural(selectedCount, 'selected file')} before creating the upload manifest.`,
            { uploadedCount: 0, totalCount: selectedCount, failedCount: 0, skippedDuplicateCount: 0 },
        );
        setUploadCheckProgress({ checked: 0, total: selectedCount });
        const precomputedHashes = new Map<File, string>();
        let preflightSkippedDuplicateCount = 0;
        const unreadableFileNames: string[] = [];
        const dedupController = new AbortController();
        uploadAbortControllersRef.current.add(dedupController);
        try {
            // Fetch the library snapshot first, then hash the complete
            // selection. Only candidates survive into the wave declaration,
            // so skipped duplicates never need /items or server bookkeeping.
            // Stop must not wait on the library snapshot download.
            const aborted = new Promise<never>((_, reject) => {
                const rejectAborted = () => reject(dedupController.signal.reason ?? new DOMException('Aborted', 'AbortError'));
                if (dedupController.signal.aborted) rejectAborted();
                else dedupController.signal.addEventListener('abort', rejectAborted, { once: true });
            });
            aborted.catch(() => undefined);
            await Promise.race([fetchKnownHashes(), aborted]);
            dedupController.signal.throwIfAborted();
            const results: Array<{ file: File; sha256: string; duplicate: boolean } | undefined>
                = new Array(filesToUpload.length);
            let cursor = 0;
            let completed = 0;
            const hashWorker = async () => {
                for (;;) {
                    // A stopped start hashes nothing further.
                    dedupController.signal.throwIfAborted();
                    const index = cursor++;
                    if (index >= filesToUpload.length) return;
                    const file = filesToUpload[index];
                    try {
                        const sha256 = await withFileHashTimeout(
                            computeSha256(file, dedupController.signal), fileHashTimeoutMs(file.size));
                        results[index] = {
                            file,
                            sha256,
                            duplicate: knownHashesRef.current.has(sha256) || libraryHashesRef.current.has(sha256),
                        };
                    } catch (error) {
                        // A cancelled start must still abort; anything else
                        // (a photo iOS can't read, a revoked file handle, a
                        // read that stalls past its time limit) only costs
                        // that one file instead of the whole selection.
                        if (dedupController.signal.aborted) throw error;
                        unreadableFileNames.push(file.name);
                    }
                    completed += 1;
                    if (completed === filesToUpload.length || completed % 10 === 0) setUploadCheckProgress({ checked: completed, total: selectedCount });
                    if (completed === filesToUpload.length || completed % 25 === 0) {
                        updateNotification(dedupNotificationId, {
                            details: `Checked ${completed}/${selectedCount} files for duplicates.`,
                            progress: { uploadedCount: completed, totalCount: selectedCount, failedCount: 0, skippedDuplicateCount: 0 },
                        });
                    }
                }
            };
            await Promise.all(Array.from({ length: Math.min(4, filesToUpload.length) }, () => hashWorker()));
            if (unreadableFileNames.length > 0) {
                addNotification(
                    'Some files were skipped',
                    `${plural(unreadableFileNames.length, 'file')} couldn't be read in time and won't be uploaded (${unreadableFileNames.slice(0, 3).join(', ')}${unreadableFileNames.length > 3 ? ', …' : ''}). If they're in iCloud Drive or on an external drive, make sure they're downloaded or connected, then select them again.`,
                );
            }
            // The snapshot lags the library by a whole open wave and still lists
            // trashed photos (their hash index rows live until purged), and the
            // session map keeps hashes of photos deleted since. So every hash is
            // confirmed against the live library: a trashed photo is not a
            // duplicate. Matches never become wave members.
            const toCheck = Array.from(new Set(results.filter((r) => r).map((r) => r!.sha256)));
            if (toCheck.length > 0) {
                const stored = await Promise.race([checkKnownUploadHashes(toCheck, dedupController.signal), aborted]);
                dedupController.signal.throwIfAborted();
                for (const hash of toCheck) {
                    if (stored[hash]) {
                        knownHashesRef.current.set(hash, stored[hash]);
                    } else {
                        knownHashesRef.current.delete(hash);
                        libraryHashesRef.current.delete(hash);
                    }
                }
                for (const result of results) if (result) result.duplicate = Boolean(stored[result.sha256]);
            }
            const candidates: File[] = [];
            const selectedHashes = new Set<string>();
            for (const result of results) {
                if (!result) continue;
                // Collapse byte-identical files inside this selection before
                // declareWaveSelection. The first occurrence is the upload
                // candidate; later copies never become wave members or stage
                // blobs. Existing-library matches are removed by the same pass.
                if (result.duplicate || selectedHashes.has(result.sha256)) {
                    preflightSkippedDuplicateCount += 1;
                }
                else {
                    selectedHashes.add(result.sha256);
                    candidates.push(result.file);
                    precomputedHashes.set(result.file, result.sha256);
                }
            }
            filesToUpload = candidates;
        } catch (error) {
            if (uploadStopRequestedRef.current && dedupController.signal.aborted) {
                // The user stopped the upload: stopActiveUpload already reset
                // the running state and announced it, so this is not a failure.
                updateNotification(dedupNotificationId, { title: 'Duplicate check stopped', details: 'Upload cancelled before any files were uploaded.' });
                uploadStartInProgressRef.current = false;
                return;
            }
            const message = getUploadErrorMessage(error, 'Could not check selected files for duplicates.');
            setUploadError(message);
            setUploading(false);
            uploadingRef.current = false;
            uploadStartInProgressRef.current = false;
            updateNotification(dedupNotificationId, { title: 'Duplicate check failed', details: message });
            return;
        } finally {
            uploadAbortControllersRef.current.delete(dedupController);
            setUploadCheckProgress(null);
        }
        if (filesToUpload.length === 0) {
            setUploadProgress({ uploadedCount: 0, totalCount: 0, failedCount: 0,
                skippedDuplicateCount: preflightSkippedDuplicateCount, mbPerSecond: 0 });
            updateNotification(dedupNotificationId, {
                title: 'No files to upload',
                details: `Skipped ${plural(preflightSkippedDuplicateCount, 'known duplicate')}.`,
                progress: { uploadedCount: 0, totalCount: 0, failedCount: 0,
                    skippedDuplicateCount: preflightSkippedDuplicateCount, mbPerSecond: 0 },
            });
            setUploading(false);
            uploadingRef.current = false;
            uploadStartInProgressRef.current = false;
            void requestUploadHashRefresh('completed');
            return;
        }
        // Count and declare only the post-deduplication candidates.
        declareWaveSelection(filesToUpload);
        setUploadProgress({ uploadedCount: 0, totalCount: filesToUpload.length, failedCount: 0,
            skippedDuplicateCount: preflightSkippedDuplicateCount });
        // requestUpload already probes this same backend before the native
        // picker even opens (pollUntilWarm(warmUpload, ...)), and on iOS the
        // gap between that and this point is however long the user spent
        // inside the picker -- almost always long enough for that probe to
        // have already landed. Re-probing from scratch here (twice, per the
        // cold-start reasoning below) was pure dead weight in that common
        // case: real network round trips the user sits through staring at a
        // picker that already closed, which is exactly the "waiting a while
        // before upload starts" gap reported on iOS. Reuse that reading
        // instead of re-earning it whenever it's still fresh.
        const cachedProbe = lastWarmProbeRef.current;
        const hasFreshProbe = Boolean(cachedProbe) && (Date.now() - cachedProbe!.at) < RTT_CACHE_MAX_AGE_MS;
        let measuredRttMs: number | undefined = hasFreshProbe ? cachedProbe!.ms : undefined;
        const warmupNotificationId = addNotification(
            hasFreshProbe ? 'Upload path ready' : 'Warming up upload path',
            hasFreshProbe
                ? 'Backend storage is ready. Starting upload.'
                : 'Waiting for backend storage and upload readiness before upload starts.',
        );
        if (!hasFreshProbe) {
            // Piggyback a real-latency reading on this warm-up call rather than
            // firing a dedicated probe request: only trust the timing when we
            // know it's actually making a fresh network call (not a dedup
            // short-circuit off some other concurrent warm-up) -- otherwise a
            // near-instant "0ms" short-circuit would look like great latency.
            const measuringRtt = !backendWarmupInFlightRef.current;
            try {
                await warmEndpoint(warmBackend, backendWarmupInFlightRef);
            } catch (err) {
                const message = getUploadErrorMessage(err, 'Warm-up failed before upload could start.');
                setUploadError(message);
                setUploading(false);
                uploadingRef.current = false;
                // Without this, a single warm-up failure (cold-start timeout, a
                // transient network blip, backend capacity pressure) wedges this
                // flag true forever -- every future requestUpload()/startUpload()
                // call bails at its own early-return guard for the rest of the
                // tab session, with no visible way out: `uploading` is already
                // false here, so the Stop button (the only other place this gets
                // reset) isn't even rendered to click.
                uploadStartInProgressRef.current = false;
                updateNotification(warmupNotificationId, {
                    title: 'Upload warm-up failed',
                    details: message,
                });
                void requestUploadHashRefresh('failed');
                return;
            }
            measuredRttMs = measuringRtt ? lastWarmProbeRef.current?.ms : undefined;
            // A cold-started backend (minReplicas: 0) pays its scale-up cost on
            // this FIRST warm-up call, making its timing look like bad network
            // latency to getAdaptiveUploadProfile's RTT gate even though the
            // network itself is fine -- fileParallelism then gets pinned low for
            // the whole session (see that gate's own comment for a prior
            // incident this caused). Re-probe now that inFlightRef is clear: a
            // cold start resolves after the first request, so this second call
            // reflects genuine RTT, while a truly slow/congested network is
            // still slow here too and correctly keeps parallelism low.
            if (measuringRtt) {
                try {
                    await warmEndpoint(warmBackend, backendWarmupInFlightRef);
                    measuredRttMs = lastWarmProbeRef.current?.ms;
                } catch {
                    // Second probe failing is itself evidence of a bad
                    // connection, not grounds to discard the first reading.
                }
            }
            updateNotification(warmupNotificationId, {
                title: 'Upload path ready',
                details: 'Backend storage is ready. Starting upload.',
            });
        }
        const totalBytes = filesToUpload.reduce((sum, file) => sum + file.size, 0);
        const uploadProfile = getAdaptiveUploadProfile(filesToUpload, { measuredRttMs });
        // Logged at the start (the batch telemetry only reports lanes when it ends): n = lanes, bytes = chunk size.
        perf.recordSpan(`upload.profile.${uploadProfile.reason.toLowerCase().replace(/[^a-z0-9]+/g, '_').slice(0, 40)}`, measuredRttMs ?? 0,
            { n: uploadProfile.fileParallelism, bytes: uploadProfile.chunkSizeBytes, rows: filesToUpload.length });
        const preparingNotificationId = dedupNotificationId;
        updateNotification(preparingNotificationId, {
            title: 'Preparing upload',
            details: `Preparing ${plural(filesToUpload.length, 'file')}, ${formatBytes(totalBytes)}. ${plural(uploadProfile.fileParallelism, 'upload lane')}, ${formatBytes(uploadProfile.chunkSizeBytes)} chunks: ${uploadProfile.reason}.`,
            progress: {
                uploadedCount: 0,
                totalCount: filesToUpload.length,
                failedCount: 0,
                skippedDuplicateCount: preflightSkippedDuplicateCount,
            },
        });

        const sessionId = `${Date.now()}-${crypto.randomUUID().slice(0, 8)}`;
        const session: PersistedUploadSession = {
            id: sessionId,
            createdAt: Date.now(),
            files: filesToUpload.map((file, index) => ({
                key: `${sessionId}:${index}:${file.name}:${file.size}:${file.lastModified}`,
                name: file.name,
                size: file.size,
                type: file.type,
                lastModified: file.lastModified,
                uploadedBytes: 0,
                skippedDuplicate: false,
                status: 'pending',
            })),
        };
        bindWaveChild(filesToUpload, session);
        const keyedHandles = new Map<string, FileSystemFileHandle>();
        if (handlesToUpload) {
            filesToUpload.forEach((file, index) => {
                const handle = handlesToUpload.get(file);
                if (handle) {
                    keyedHandles.set(session.files[index].key, handle);
                }
            });
        }

        let uploadRunStarted = false;
        try {
            persistSession(session);
            // Open only (fast, single call). Live registration follows in
            // runUploadSession once the exact pending manifest is known.
            // Shadow failures are contained by the sync client.
            await ensureWaveShadowSessionAdmitted(session);
            uploadSourceFilesRef.current = new Map(session.files.map((meta, index) => [meta.key, filesToUpload[index]]));
            uploadPrecomputedHashesRef.current = new Map(session.files.map((meta, index) => [
                meta.key,
                precomputedHashes.get(filesToUpload[index])!,
            ]));
            uploadHandlesRef.current = keyedHandles;
            // Not awaited: the actual upload only needs uploadSourceFilesRef
            // (already set above), so there's no reason to block starting on
            // this -- resume-after-reload is a nice-to-have, not a
            // prerequisite for this tab's own upload to proceed.
            void cacheUploadFilesForResume(session, filesToUpload, keyedHandles);
            if (uploadStopRequestedRef.current) {
                await cleanupUnfinishedUploadArtifacts(session);
                await clearPersistedSession();
                updateNotification(preparingNotificationId, {
                    title: 'Upload stopped',
                    details: 'Upload was stopped before file transfer started.',
                });
                setUploading(false);
                uploadingRef.current = false;
                return;
            }
            // From here on, `uploading` (already true) plus runUploadSession's
            // own isResumingUploadRef guard cover re-entrancy for the rest of
            // the transfer -- clear the "starting" flag now instead of waiting
            // for this whole (possibly long) session to finish, so requestUpload
            // can let the picker open again to queue files from another folder.
            uploadStartInProgressRef.current = false;
            uploadRunStarted = true;
            await runUploadSession(session, { notificationId: preparingNotificationId, uploadProfile,
                preflightSkippedDuplicateCount });
        } catch (err) {
            const message = getUploadErrorMessage(err, 'Upload could not start.');
            setUploadError(message);
            setUploading(false);
            uploadingRef.current = false;
            updateNotification(preparingNotificationId, {
                title: 'Upload could not start',
                details: message,
            });
        } finally {
            if (!uploadRunStarted) {
                void requestUploadHashRefresh(uploadStopRequestedRef.current ? 'stopped' : 'failed');
            }
            uploadStartInProgressRef.current = false;
        }
    }, [
        addNotification,
        cleanupUnfinishedUploadArtifacts,
        clearPersistedSession,
        dropUnsupportedUploadFiles,
        persistSession,
        warmBackend,
        warmEndpoint,
        retryPersistedUploadSession,
        runUploadSession,
        setUploadError,
        updateNotification,
        uploading,
    ]);

    offerPausedUploadRef.current = () => {
        const waiting = (pendingUploadSessionRef.current?.files ?? []).filter((file) => file.status !== 'done').length;
        void confirmDialog({
            title: 'You have a paused upload',
            message: `${plural(waiting, 'photo')} from it are still waiting. Resume it, or discard it (Discard on the upload bar) to choose new photos.`,
            confirmLabel: 'Resume upload',
            cancelLabel: 'Not now',
        }).then((resume) => { if (resume) void retryPersistedUploadSession(); });
    };

    const requestUpload = useCallback(() => {
        if (pendingUploadSessionRef.current && !uploading && !isResumingUploadRef.current
            && !uploadStartInProgressRef.current && !uploadDiscardInProgressRef.current) {
            offerPausedUpload();
            return;
        }
        if (uploadStartInProgressRef.current) {
            const message = 'Wait for the current upload preparation to finish before selecting more files.';
            addNotification('Upload already starting', message);
            showToast(message, { variant: 'error', panel: false });
            return;
        }
        // While actively uploading, skip the warm-up poll (the backend is
        // already warm) but still let the picker open so files from another
        // folder can be queued -- see startUpload's `uploading` branch.
        if (!uploading) {
            armUploadWarmupCeiling();
            void pollUntilWarm(warmUpload, uploadWarmupInFlightRef, uploadWarmupStopRef);
        }
        // No await: keep the native picker click in the original user gesture.
        const prefetch = { startedAt: Date.now(), promise: fetchKnownHashes(true) };
        pickerHashPrefetchRef.current = prefetch;
        void prefetch.promise.then((count) => {
            // An unavailable snapshot should get a fresh chance after selection.
            if (count === 0 && pickerHashPrefetchRef.current === prefetch) {
                pickerHashPrefetchRef.current = null;
            }
        });
        // One-time, pre-picker warning for large libraries on constrained
        // devices. This fires before the native picker opens -- the one
        // moment we're not blind to what's about to happen -- because
        // MAX_MOBILE_SELECTION_SIZE's own check can't run until the picker
        // has already closed and handed files back (or, per the live
        // ~6000-file ceiling, may never hand anything back at all). Gated to
        // once per browser via localStorage so it doesn't nag on every
        // upload.
        if (isConstrainedUploadDevice()) {
            try {
                if (!localStorage.getItem(MOBILE_SELECTION_TIP_STORAGE_KEY)) {
                    localStorage.setItem(MOBILE_SELECTION_TIP_STORAGE_KEY, '1');
                    const tipMessage = `For reliable uploads on this device, select about ${MOBILE_PICK_BATCH_HINT} photos at a time and tap Add again for the next batch. The picker prepares every selected photo before it closes (roughly 0.2 s each), so ${MOBILE_PICK_BATCH_HINT} closes in about a minute while thousands can take over ten. Uploads of earlier batches keep running meanwhile.`;
                    addNotification('Large libraries: select in batches', tipMessage);
                    showToast(tipMessage, { timeout: 8000, panel: false });
                }
            } catch {
                // Private-browsing/quota errors just mean this one-time tip
                // may repeat -- not worth failing the upload over.
            }
        }
        // Chrome/Edge desktop only (unsupported in Safari/Firefox and on
        // mobile -- isFileSystemAccessSupported() is false there, so this
        // always falls through to the classic <input> picker below). Picking
        // via File System Access instead of the hidden <input> gets each file
        // a persistable handle, which is what lets a large desktop batch (the
        // camera-import case) resume after a reload without the manual
        // reselect-and-match flow the <input> path still needs. Not run
        // through attachSelectedFilesToPendingSession's paused-session
        // matching: any earlier paused session on this browser is expected to
        // resume on its own via those same handles (see retryPersistedUploadSession/
        // the auto-resume effect), so a fresh pick here is always a new batch.
        if (isFileSystemAccessSupported()) {
            void (async () => {
                const picked = await pickUploadFilesViaFileSystemAccess();
                stopUploadWarmup();
                if (picked.length === 0) {
                    return;
                }
                const handles = new Map(picked.map(({ file, handle }) => [file, handle]));
                await startUpload(picked.map(({ file }) => file), handles);
            })();
            return;
        }
        pickerOpenedAtRef.current = Date.now();
        if (isConstrainedUploadDevice()) {
            clearPickerWait();
            pickerWaitTimerRef.current = setTimeout(() => setPickerWaitNotice(true), PICKER_WAIT_NOTICE_DELAY_MS);
        }
        uploadInputRef.current?.click();
    }, [addNotification, armUploadWarmupCeiling, clearPickerWait, offerPausedUpload, pollUntilWarm, startUpload, stopUploadWarmup, uploading, warmUpload]);

    const resumeAllPendingUploads = useCallback(async () => {
        await retryPersistedUploadSession();
    }, [retryPersistedUploadSession]);

    // Splits a large fresh selection into <=MAX_FRESH_UPLOAD_BATCH_SIZE
    // chunks instead of handing it to startUpload in one shot: only the
    // first chunk starts immediately, the rest queue through
    // queuedUploadBatchesRef -- the exact mechanism startUpload's own
    // `uploading` branch already uses for files picked while an upload is
    // running, which is the one code path confirmed live to handle 1300+
    // files reliably. See MAX_FRESH_UPLOAD_BATCH_SIZE's own comment for why
    // immediate-vs-deferred seems to matter here.
    // Pure queuing, no immediate start -- for callers that already know
    // something else is about to occupy runUploadSession's shared refs (e.g.
    // resuming a handful of matched stale files below) and so can't safely
    // start these immediately even though `uploading` may still read false
    // at the moment of the call.
    const enqueueUploadFilesInBatches = useCallback((files: File[]) => {
        if (files.length === 0) {
            return;
        }
        const maxBatchSize = getMaxFreshUploadBatchSize();
        for (let i = 0; i < files.length; i += maxBatchSize) {
            queuedUploadBatchesRef.current.push(files.slice(i, i + maxBatchSize));
        }
        setQueuedUploadFileCount((count) => count + files.length);
    }, []);

    const startUploadInBatches = useCallback((files: File[]) => {
        if (pendingUploadSessionRef.current || uploadStartInProgressRef.current) {
            void startUpload(files);
            return;
        }
        const maxBatchSize = getMaxFreshUploadBatchSize();
        if (files.length <= maxBatchSize) {
            void startUpload(files);
            return;
        }
        const firstBatch = files.slice(0, maxBatchSize);
        const remainder = files.slice(maxBatchSize);
        enqueueUploadFilesInBatches(remainder);
        addNotification(
            'Large selection split into batches',
            `${plural(files.length, 'file')} split into batches of up to ${maxBatchSize}. The first batch is starting now; the rest will follow automatically as each one finishes.`,
        );
        void startUpload(firstBatch);
    }, [addNotification, startUpload, enqueueUploadFilesInBatches]);

    const handleUploadSelection = useCallback((event: React.ChangeEvent<HTMLInputElement>) => {
        stopUploadWarmup();
        clearPickerWait();
        const pickerOpenedAt = pickerOpenedAtRef.current;
        pickerOpenedAtRef.current = null;
        const pickerOpenDurationMs = pickerOpenedAt !== null ? Date.now() - pickerOpenedAt : null;
        const pickedFiles = event.target.files ? Array.from(event.target.files) : [];
        perf.recordSpan('upload.picker.change', pickerOpenDurationMs ?? 0, {
            rows: pickedFiles.length,
            bytes: pickedFiles.reduce((sum, file) => sum + file.size, 0),
        });
        const selectedFiles = dropUnsupportedUploadFiles(pickedFiles);
        if (selectedFiles.length > MAX_MOBILE_SELECTION_SIZE && isConstrainedUploadDevice()) {
            console.warn('Rejected oversized mobile upload selection.', {
                count: selectedFiles.length,
                limit: MAX_MOBILE_SELECTION_SIZE,
            });
            setUploadError(
                `Selected ${selectedFiles.length.toLocaleString()} files -- more than this device handles reliably in one go. `
                + `Select up to ${MAX_MOBILE_SELECTION_SIZE.toLocaleString()} files at a time.`,
            );
            event.target.value = '';
            return;
        }
        if (selectedFiles.length === 0) {
            pickerHashPrefetchRef.current = null;
            if (!uploadingRef.current) {
                libraryHashFetchGenerationRef.current += 1;
                libraryHashFetchRef.current?.controller.abort();
                libraryHashFetchRef.current = null;
                libraryHashFetchedAtRef.current = null;
            }
            // Indistinguishable from here whether the user cancelled the
            // picker (routine, happens constantly -- must not toast on this)
            // or the native picker itself failed to return any files for a
            // very large selection (seen live with 1888 items: no upload
            // network call ever fired, and the tab stayed alive the whole
            // time per a HAR capture, ruling out the earlier OOM-crash
            // theory for this specific case -- see
            // mobile-safari-large-batch-upload-crash). A console breadcrumb
            // costs nothing for ordinary users but gives the next devtools
            // session something HAR alone can't show.
            if (pickedFiles.length === 0) {
                console.warn('Upload picker closed with no files selected.', {
                    rawFileListLength: event.target.files?.length ?? null,
                    pickerOpenDurationMs,
                });
            }
            // A deliberate Cancel dismisses the picker almost instantly. The
            // picker sitting open far longer than that and STILL coming back
            // empty is the one case where "no files" is very unlikely to be
            // an ordinary cancel -- surface it instead of leaving the user
            // with a picker that just closed and nothing else. See
            // PICKER_LIKELY_FAILED_THRESHOLD_MS's own comment.
            if (
                pickedFiles.length === 0
                && pickerOpenDurationMs !== null
                && pickerOpenDurationMs > PICKER_LIKELY_FAILED_THRESHOLD_MS
                && isConstrainedUploadDevice()
            ) {
                const message = 'The photo picker closed without selecting anything. This can happen with very large '
                    + 'selections on iPhone/iPad -- try again with a smaller batch (around 1,500-2,000 photos at a time).';
                addNotification('Selection didn\'t come through', message);
                showToast(message, { variant: 'error', timeout: 8000, panel: false });
            }
        }
        if (selectedFiles.length > 0) {
            // loadPersistedSession() reflects the live session while a healthy
            // upload is actively running too, so gate that fallback on
            // !uploading -- otherwise files picked from a second folder
            // mid-upload would be matched against the in-flight session's
            // files (and fail to match) instead of being queued via
            // startUpload below. isResumingUploadRef.current is ALSO required
            // now, not just !uploading: runUploadSession flips `uploading`
            // false as soon as bytes finish transferring, while its
            // background finalize/retry tail (isResumingUploadRef) can still
            // be running and still persisting the in-flight session to
            // localStorage with non-'done' files -- without this,
            // loadPersistedSession() would match that still-active session
            // and misroute a new selection into "attach to paused session"
            // instead of queueing it via startUpload.
            const pausedSession = pendingUploadSessionRef.current
                || pendingUploadSession
                || (!uploading && !isResumingUploadRef.current ? loadPersistedSession() : null);
            if (pausedSession) {
                void (async () => {
                    try {
                        const { matchedCount, unmatchedFiles } = await attachSelectedFilesToPendingSession(selectedFiles);
                        // A broader reselection (e.g. the whole folder, or a
                        // much larger date range, instead of just the
                        // original picks) can include files that were never
                        // part of this paused session at all -- upload those
                        // as their own batch instead of silently dropping
                        // them. startUpload's own dedupe check still applies,
                        // so anything already fully uploaded gets skipped
                        // there too.
                        //
                        // Queued/started BEFORE awaiting the resume below,
                        // not after: runUploadSession can't safely run twice
                        // at once (it shares refs like uploadSourceFilesRef
                        // across calls), so if a resume is about to run this
                        // bulk of new files must be queued rather than
                        // started immediately -- but queuing itself must
                        // happen right away. A large new selection (e.g.
                        // 4000 files) that happens to overlap by a handful of
                        // names with a stale paused session used to sit
                        // silently behind `await retryPersistedUploadSession()`
                        // here, with nothing visibly starting until that
                        // resume (of only the few matched files) finished --
                        // indistinguishable from a total failure if that
                        // resume was itself slow.
                        if (unmatchedFiles.length > 0) {
                            if (matchedCount > 0) {
                                enqueueUploadFilesInBatches(unmatchedFiles);
                                addNotification(
                                    'New files found',
                                    `${plural(unmatchedFiles.length, 'file')} in this selection weren't part of the paused upload -- queued to start once it resumes.`,
                                );
                            } else {
                                // Zero overlap with the paused session -- a
                                // genuinely new, unrelated selection.
                                // startUploadInBatches would route straight
                                // into startUpload's own pendingUploadSession
                                // guard (a paused session is still sitting
                                // here, by definition of this whole branch)
                                // and get rejected with nothing but an
                                // easy-to-miss toast -- these files would
                                // never upload. Queue them instead: the drain
                                // effect below starts them automatically once
                                // the paused session is resolved (Retry or
                                // Discard).
                                enqueueUploadFilesInBatches(unmatchedFiles);
                                addNotification(
                                    'Upload queued',
                                    `${plural(unmatchedFiles.length, 'file')} queued -- resolve the paused upload (Retry or Discard) to start them.`,
                                );
                            }
                        }
                        if (matchedCount > 0) {
                            addNotification('Files reselected', `${plural(matchedCount, 'file')} reattached to the paused upload.`);
                            await retryPersistedUploadSession();
                        } else if (unmatchedFiles.length === 0) {
                            addNotification('No paused files matched', 'Select the same file names, sizes, and modified dates from the paused upload.');
                            setUploadError('Selected files did not match the paused upload. Choose the original files to retry.');
                        }
                    } catch (err) {
                        // Unguarded before this fix: a throw anywhere above
                        // (matching, resuming) became a silent unhandled
                        // promise rejection -- the whole selection would just
                        // do nothing with zero visible feedback.
                        console.error('Reselecting files against the paused upload failed.', err);
                        setUploadError(getUploadErrorMessage(err, 'Reselecting files failed unexpectedly. Try Upload again.'));
                    }
                })();
            } else {
                startUploadInBatches(selectedFiles);
            }
        }

        event.target.value = '';
    }, [
        addNotification,
        attachSelectedFilesToPendingSession,
        clearPickerWait,
        dropUnsupportedUploadFiles,
        enqueueUploadFilesInBatches,
        loadPersistedSession,
        pendingUploadSession,
        retryPersistedUploadSession,
        setUploadError,
        startUploadInBatches,
        stopUploadWarmup,
        uploading,
    ]);

    useEffect(() => {
        const input = uploadInputRef.current;
        if (!input) return;
        const onCancel = () => {
            pickerHashPrefetchRef.current = null;
            if (!uploadingRef.current) {
                libraryHashFetchGenerationRef.current += 1;
                libraryHashFetchRef.current?.controller.abort();
                libraryHashFetchRef.current = null;
                libraryHashFetchedAtRef.current = null;
            }
            const openedAt = pickerOpenedAtRef.current;
            pickerOpenedAtRef.current = null;
            clearPickerWait();
            stopUploadWarmup();
            perf.recordSpan('upload.picker.cancel', openedAt === null ? 0 : Date.now() - openedAt, { rows: 0 });
            // A cancel can also mean native acquisition failed; do not label it as an upload error.
            if (openedAt !== null && Date.now() - openedAt > PICKER_LIKELY_FAILED_THRESHOLD_MS) {
                showToast('No files were received from the picker. If you selected files, try selecting them again.', { timeout: 8000 });
            }
        };
        input.addEventListener('cancel', onCancel);
        return () => input.removeEventListener('cancel', onCancel);
    }, [clearPickerWait, stopUploadWarmup]);

    // Drain queued folder/batch selections (queuedUploadBatchesRef) once the
    // active session is fully clear -- i.e. it finished cleanly and isn't
    // sitting in a paused/needs-retry state. See startUpload's `uploading`
    // branch for how batches get queued, and stopActiveUpload for why an
    // explicit stop clears the queue instead of letting it drain here.
    //
    // backgroundUploadTailActive, not just `uploading`: runUploadSession now
    // flips `uploading` false as soon as bytes finish transferring, while its
    // background finalize/retry tail can still be running (isResumingUploadRef
    // held). Without this check, this effect would fire the instant
    // `uploading` goes false and call startUpload for the next queued batch,
    // which would immediately no-op against runUploadSession's still-held
    // re-entrancy guard -- silently losing that batch instead of starting it
    // once the tail actually finishes.
    useEffect(() => {
        if (uploading || pendingUploadSession || backgroundUploadTailActive) {
            return;
        }
        if (queuedUploadBatchesRef.current.length === 0) {
            // The wave that was deferring failures (see runUploadSession's
            // pause branch) has now fully drained -- surface everything it
            // dropped in one summary instead of per-batch noise.
            if (waveDeferredFailuresRef.current.length > 0) {
                const deferred = waveDeferredFailuresRef.current;
                waveDeferredFailuresRef.current = [];
                addNotification(
                    'Some files need reselecting',
                    `${plural(deferred.length, 'file')} across this wave failed and couldn't be auto-retried. Reselect them to upload: ${deferred.slice(0, 10).join(', ')}${deferred.length > 10 ? `, and ${deferred.length - 10} more` : ''}.`,
                );
            }
            return;
        }
        const nextBatch = queuedUploadBatchesRef.current.shift();
        if (nextBatch && nextBatch.length > 0) {
            setQueuedUploadFileCount((count) => Math.max(0, count - nextBatch.length));
            void startUpload(nextBatch);
        }
    }, [uploading, pendingUploadSession, backgroundUploadTailActive, uploadQueueDrainSignal, startUpload, addNotification]);

    useEffect(() => {
        const restored = loadPersistedSession();
        // Resume-cache blobs are keyed `${sessionId}:...`; anything not
        // belonging to the restored session is left over from a closed/crashed
        // tab or a failed delete and only eats this origin's storage quota.
        // Runs at load, before this tab starts an upload of its own.
        void idbSweepOrphans((key) => !!restored && key.startsWith(`${restored.id}:`)).catch(() => undefined);
        pruneStaleWaveOperations(WAVE_RECORD_MAX_AGE_MS, restored?.waveOperationId);
        if (!restored) {
            return;
        }

        const incomplete = restored.files.some((file) => file.status !== 'done');
        if (!incomplete) {
            void clearPersistedSession();
            return;
        }

        // See STALE_UPLOAD_SESSION_MAX_AGE_MS: a paused session this old is
        // treated as abandoned rather than restored, so it stops blocking new
        // uploads and its cached IndexedDB blobs get freed instead of sitting
        // there indefinitely.
        if (Date.now() - restored.createdAt > STALE_UPLOAD_SESSION_MAX_AGE_MS) {
            void cleanupUnfinishedUploadArtifacts(restored).then(() => clearPersistedSession());
            return;
        }

        persistSession(restored);
        if (!waveLiveEnabled()) void ensureWaveShadowSessionAdmitted(restored);
        setPendingUploadSessionLive(restored);
        // No second "Upload paused" entry on reload: the upload's own bell entry (kept in the notification
        // history) already says it is paused, and the dock offers Resume and Discard.
        // autoResumeAttemptedRef only stops THIS mount's effect from calling
        // retryPersistedUploadSession twice (e.g. a dev-mode double-invoke).
        // The retry-attempt cap that matters across reloads -- and across
        // every other caller of retryPersistedUploadSession -- lives inside
        // that function itself (see MAX_UPLOAD_RETRY_ATTEMPTS). Checking the
        // count here too just skips starting a pointless cache scan when we
        // already know this session is capped.
        if (!waveLiveEnabled() && !autoResumeAttemptedRef.current
            && readUploadRetryAttemptCount(localStorage, restored.id) < MAX_UPLOAD_RETRY_ATTEMPTS) {
            autoResumeAttemptedRef.current = true;
            void retryPersistedUploadSession();
        }
    }, [addNotification, cleanupUnfinishedUploadArtifacts, clearPersistedSession, loadPersistedSession, persistSession, setPendingUploadSessionLive]);

    // Keep the backend warm only for browser-side processing, not for uploads.
    // Uploads are already direct-to-blob (see uploadFileInChunks) -- the backend
    // is only touched briefly per file (init + finalize, both batched across
    // several files per call -- see requestBatchedInit/requestBatchedFinalize),
    // and those batch calls retry through a cold start (postUploadWithRetry),
    // so there's no need to pay to keep a replica warm for the whole transfer.
    // Pinging /health every 30s for the duration of a large batch (which can run
    // for a long time, especially backgrounded via BackgroundKeepAlive) was
    // billing the backend as continuously active even though it does almost no
    // work during the transfer itself -- the single biggest lever in the backend
    // cost complaint this was built to address. Pinging /health around the clock
    // kept the scaled-to-zero backend billing 24/7 whenever a tab stayed open;
    // idle browsing wakes it on demand and the cold-start handling covers the rest.
    useEffect(() => {
        if (!browserProcessingActive) {
            stopBackendKeepalive();
            return undefined;
        }
        startBackendKeepalive();
        return () => stopBackendKeepalive();
    }, [browserProcessingActive, startBackendKeepalive, stopBackendKeepalive]);

    useEffect(() => {
        void startBrowserProcessing();
    }, [startBrowserProcessing]);

    // Safety-net poll for pending browser-processing work that the explicit
    // trigger sites (upload completion, notifications, keep-alive ticks, deep
    // links) might have missed -- those already self-reschedule immediately
    // while there's real work (see the setTimeout(0) re-arm inside
    // startBrowserProcessing above), so this loop only matters once things go
    // quiet. It used to run a flat 30s setInterval forever, which meant any
    // tab that had ever loaded on-device AI kept waking a scaled-to-zero
    // backend every 30s indefinitely, even long after the queue drained.
    // Backing off (capped at 5 minutes) keeps the safety net -- pending work
    // is still picked up eventually -- without paying for it at full
    // frequency while genuinely idle.
    useEffect(() => {
        const BASE_DELAY_MS = 30000;
        const MAX_DELAY_MS = 5 * 60 * 1000;
        let cancelled = false;
        const schedule = (delayMs: number) => {
            browserProcessingTimerRef.current = window.setTimeout(tick, delayMs);
        };
        const tick = () => {
            if (!hasForegroundDemand()) { schedule(MAX_DELAY_MS); return; }
            void startBrowserProcessing().then((processedCount) => {
                if (cancelled) {
                    return;
                }
                browserProcessingPollDelayRef.current = processedCount > 0
                    ? BASE_DELAY_MS
                    : Math.min(browserProcessingPollDelayRef.current * 2, MAX_DELAY_MS);
                schedule(browserProcessingPollDelayRef.current);
            });
        };
        schedule(browserProcessingPollDelayRef.current);
        return () => {
            cancelled = true;
            if (browserProcessingTimerRef.current !== null) {
                window.clearTimeout(browserProcessingTimerRef.current);
                browserProcessingTimerRef.current = null;
            }
        };
    }, [startBrowserProcessing]);

    useEffect(() => {
        // backgroundUploadTailActive included: closing the tab while finalize
        // calls are still in flight (or still sitting in the batch debounce
        // window) abandons them mid-request -- those files' blobs are already
        // in storage but would never get a metadata row, orphaning them until
        // a future resume happens to notice the persisted session's still-
        // 'finalizing' status. `uploading` alone no longer covers this window
        // now that runUploadSession flips it false as soon as bytes finish
        // transferring, ahead of that background tail completing.
        const active = uploading || backgroundUploadTailActive || uploadStartInProgressRef.current;
        try {
            sessionStorage.setItem('photostore.upload.active', active ? '1' : '0');
        } catch {
            // Ignore storage failures; the unload guard below still protects the current tab.
        }
        if (!active) {
            return undefined;
        }
        const handleBeforeUnload = (event: BeforeUnloadEvent) => {
            // A dead session redirects to login; vetoing that leaves the page stuck.
            if (isSessionExpiryRedirecting()) return;
            event.preventDefault();
            event.returnValue = '';
        };
        window.addEventListener('beforeunload', handleBeforeUnload);
        return () => window.removeEventListener('beforeunload', handleBeforeUnload);
    }, [uploading, backgroundUploadTailActive]);

    const browserAiReasonText = formatBrowserAiReason(browserAiModelState);
    const browserAiButtonDisabled = browserAiModelState.status === 'checking'
        || browserAiModelState.status === 'loading'
        || browserAiModelState.status === 'available'
        || browserAiModelState.status === 'unsupported';
    const browserAiButtonLabel = browserAiModelState.status === 'available'
        ? (browserProcessingActive ? 'Processing in background' : 'Browser AI ready')
        : browserAiModelState.status === 'loading' || browserAiModelState.status === 'checking'
            ? 'Loading browser AI'
            : browserAiModelState.status === 'unsupported'
                ? 'Browser AI not supported'
                : browserAiModelState.status === 'unavailable'
                    ? `Retry browser AI: ${browserAiReasonText}`
                    : 'Browser AI not loaded. Click to load';
    const browserAiButtonClass = `btn btn-soft icon-btn browser-ai-model-btn browser-ai-model-${browserAiModelState.status}`;

    const clusteringStatusLabel = useMemo(() => clusteringActivityLabel(activeJobs), [activeJobs]);
    const clusteringActive = clusteringStatusLabel !== '';
    const ipworkStatusLabel = useMemo(() => ipworkActivityLabel(activeJobs), [activeJobs]);
    const ipworkActive = ipworkStatusLabel !== '';

    const value = useMemo<AppServicesContextValue>(() => ({
        notifications,
        unreadCount,
        addNotification,
        updateNotification,
        clearNotifications,
        markAllNotificationsRead,
        resendInvite,
        browserAiModelState,
        browserAiLoadProgress,
        browserAiButtonDisabled,
        browserAiButtonLabel,
        browserAiButtonClass,
        loadBrowserAiModel,
        uploading,
        retryingUpload,
        uploadActive: uploading || backgroundUploadTailActive,
        uploadProgress: uploading || backgroundUploadTailActive ? uploadProgress : null,
        uploadCheckProgress,
        pendingUploadSummary,
        pendingUploadFailedFiles,
        queuedUploadFileCount,
        requestUpload,
        startUpload,
        resumeAllPendingUploads,
        stopActiveUpload,
        pauseActiveUpload,
        pausingUpload,
        cancelRemainingUpload,
        retryPersistedUploadSession,
        discardPersistedUploadSession,
        registerUploadCompletionHandler,
        registerDataRefreshHandler,
        registerUploadErrorHandler,
        releaseKnownHashesForFilenames,
        startBrowserProcessing,
        browserProcessingActive,
        activeJobs,
        registerToolsPageJobPolling,
        clusteringActive,
        clusteringStatusLabel,
        ipworkActive,
        ipworkStatusLabel,
        libraryIndexReady,
    }), [
        notifications,
        unreadCount,
        addNotification,
        updateNotification,
        clearNotifications,
        markAllNotificationsRead,
        resendInvite,
        browserAiModelState,
        browserAiLoadProgress,
        browserAiButtonDisabled,
        browserAiButtonLabel,
        browserAiButtonClass,
        loadBrowserAiModel,
        uploading,
        retryingUpload,
        backgroundUploadTailActive,
        uploadProgress,
        uploadCheckProgress,
        pendingUploadSummary,
        pendingUploadFailedFiles,
        queuedUploadFileCount,
        requestUpload,
        startUpload,
        resumeAllPendingUploads,
        stopActiveUpload,
        pauseActiveUpload,
        pausingUpload,
        cancelRemainingUpload,
        retryPersistedUploadSession,
        discardPersistedUploadSession,
        registerUploadCompletionHandler,
        registerDataRefreshHandler,
        registerUploadErrorHandler,
        releaseKnownHashesForFilenames,
        startBrowserProcessing,
        browserProcessingActive,
        activeJobs,
        registerToolsPageJobPolling,
        clusteringActive,
        clusteringStatusLabel,
        ipworkActive,
        ipworkStatusLabel,
        libraryIndexReady,
    ]);

    return (
        <AppServicesContext.Provider value={value}>
            {children}
            {pickerWaitNotice && (
                <div className="app-toast-stack" role="status" aria-live="polite">
                    <div className="app-toast is-visible">
                        <span className="app-toast__text">
                            Your device is still preparing the photos you selected. Large selections can take a few
                            minutes before the upload starts. Please wait and don&apos;t tap Add again.
                        </span>
                    </div>
                </div>
            )}
            <input
                ref={uploadInputRef}
                type="file"
                accept={pickerAccept}
                multiple
                onChange={handleUploadSelection}
                className="hidden-upload-input"
            />
        </AppServicesContext.Provider>
    );
};
