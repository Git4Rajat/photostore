import { get } from './apiClient';
import { noteIndexActivity } from './indexDemand';
import { subscribeLibraryChanges } from './libraryChanges';
import { publishNotification } from './notificationSink';
import { sessionScope } from './sessionScope';

// Follows the long actions the server runs as queued jobs (see docs/job-contract.md).
// A starter hands over the job id with `trackJob`. The tracker reads the jobs by id from core,
// keeps the active ids in local storage so a refresh resumes them, and calls the starter back once
// when a job ends. The Activity card shows what it holds. A dropped read costs a slower update, never
// a wrong state: GET /api/jobs stays the authority.

export type JobState = 'queued' | 'running' | 'done' | 'partial' | 'failed' | 'skipped' | 'unknown';

export interface JobView {
    jobId: string;
    status: JobState | string;
    kind: string;
    title: string;
    message: string;
    activeText: string;
    /** For a queued job: what it waits for ("Waiting for 2 earlier tasks. Now: restoring 25 photos."). */
    waitingText?: string;
    /** What the job does, lower case ("restoring 25 photos"); "another task" when the type has no wording. */
    workName?: string;
    error?: string | null;
    errorCode?: string | null;
    percent?: number | null;
    totalItems?: number;
    processedItems?: number;
    failedItems?: number;
    /** True when the server kept the names of the items that failed. */
    hasFailedList?: boolean;
    /** The album a finished smart-album job made. */
    albumId?: string;
    updatedAt?: string;
}

export interface TrackedJob {
    jobId: string;
    /** Wording shown until the server sends its own, for example "Deleting 3,000 photos…". */
    label: string;
    startedAt: number;
    scope: string;
    view?: JobView;
    /** Set when the job reached a final state. */
    settledAt?: number;
}

export interface TrackOptions {
    label: string;
    /** Called once when the job ends in this browser session. Not kept across a refresh. */
    onSettled?: (view: JobView) => void;
    /** Also put the result in the notification bell. */
    notify?: boolean;
}

const STORAGE_KEY = 'photostore.jobs.v1';
const SETTLED = new Set(['done', 'partial', 'failed', 'skipped']);
// Jobs another device started: only the kinds that have no card of their own.
const ADOPT_KINDS = new Set(['bulk_mutation', 'library_clean', 'library_download', 'recluster', 'find_faces', 'cluster']);
// An id the server does not know yet may only be late. After this long it is dropped.
const UNKNOWN_GRACE_MS = 60_000;
const MAX_TRACKED = 20;
// A return to the page looks for jobs started elsewhere again, at most this often.
const ADOPT_GAP_MS = 30_000;
const REQUEST = { singleAttempt: true, timeout: 15000 };

/** Names of the items a finished job could not change. Empty when the server kept none or the read fails. */
export async function fetchFailedItems(jobId: string): Promise<string[]> {
    try {
        const body = await get<{ filenames?: string[] }>(`/api/jobs/${encodeURIComponent(jobId)}/failed-items`, REQUEST);
        return Array.isArray(body?.filenames) ? body.filenames : [];
    } catch {
        return [];
    }
}

export const isSettled = (status: string): boolean => SETTLED.has(status);

/** Read every 5 s at first, then slower. Stops by itself when nothing is active.
 * With the push socket up, a message says when a job ended and only a safety read remains. */
export const pollDelay = (ageMs: number, pushLive = false): number => (pushLive ? 60_000
    : ageMs < 2 * 60_000 ? 5_000 : ageMs < 10 * 60_000 ? 15_000 : 30_000);

let jobs: TrackedJob[] = [];
let snapshot: readonly TrackedJob[] = [];
const callbacks = new Map<string, TrackOptions>();
const listeners = new Set<() => void>();
const unknownSince = new Map<string, number>();
let timer: ReturnType<typeof setTimeout> | undefined;
let running = false;
let reading = false;
let loaded = false;
let adoptedAt = 0;
let pushLive = false;
let readAgain = false;

const emit = () => { snapshot = [...jobs]; listeners.forEach((listener) => listener()); };

const persist = () => {
    try {
        const active = jobs.filter((job) => !job.settledAt)
            .map(({ jobId, label, startedAt, scope }) => ({ jobId, label, startedAt, scope }));
        localStorage.setItem(STORAGE_KEY, JSON.stringify(active));
    } catch { /* Private mode or blocked storage: the tracker still works until a refresh. */ }
};

const load = () => {
    if (loaded) return;
    loaded = true;
    try {
        const stored = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]');
        if (!Array.isArray(stored)) return;
        for (const item of stored) {
            if (item && typeof item.jobId === 'string' && typeof item.scope === 'string' && !jobs.some((job) => job.jobId === item.jobId)) {
                jobs.push({ jobId: item.jobId, label: String(item.label || 'Working…'), startedAt: Number(item.startedAt) || Date.now(), scope: item.scope });
            }
        }
        snapshot = [...jobs];
    } catch { /* Ignore a damaged value. */ }
};

const mine = (): TrackedJob[] => { const scope = sessionScope(); return jobs.filter((job) => job.scope === scope); };

/** Stable between changes, so a React external-store hook can read it. Filter with `jobsInScope`. */
export const getJobsSnapshot = (): readonly TrackedJob[] => { load(); return snapshot; };

export const jobsInScope = (list: readonly TrackedJob[]): TrackedJob[] => { const scope = sessionScope(); return list.filter((job) => job.scope === scope); };

export const subscribeJobs = (listener: () => void): (() => void) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
};

/** Follow a job the server accepted. A second call for the same id only adds a callback. */
export const trackJob = (jobId: string, options: TrackOptions): void => {
    load();
    if (!jobId) return;
    const existing = jobs.find((job) => job.jobId === jobId);
    if (existing) {
        if (options.onSettled || options.notify) callbacks.set(jobId, { ...callbacks.get(jobId), ...options });
        return;
    }
    jobs = [{ jobId, label: options.label, startedAt: Date.now(), scope: sessionScope() }, ...jobs].slice(0, MAX_TRACKED);
    callbacks.set(jobId, options);
    persist();
    emit();
    // The push socket stays open only while index work is in demand: a followed job counts.
    noteIndexActivity();
    schedule(0);
};

export const dismissJob = (jobId: string): void => {
    jobs = jobs.filter((job) => job.jobId !== jobId);
    callbacks.delete(jobId);
    unknownSince.delete(jobId);
    persist();
    emit();
};

export const dismissSettledJobs = (): void => {
    const scope = sessionScope();
    jobs = jobs.filter((job) => !(job.scope === scope && job.settledAt));
    persist();
    emit();
};

const settle = (job: TrackedJob, view: JobView) => {
    job.view = view;
    job.settledAt = Date.now();
    const options = callbacks.get(job.jobId);
    callbacks.delete(job.jobId);
    persist();
    if (options?.notify) publishNotification(view.title || job.label, view.message || '');
    try { options?.onSettled?.(view); } catch { /* A broken callback must not stop the tracker. */ }
};

const readOnce = async (): Promise<void> => {
    const active = mine().filter((job) => !job.settledAt);
    if (!active.length) return;
    const ids = active.slice(0, 50).map((job) => job.jobId);
    const body = await get<{ jobs?: JobView[] }>(`/api/jobs?ids=${ids.map(encodeURIComponent).join(',')}`, REQUEST);
    const views = new Map((Array.isArray(body?.jobs) ? body.jobs : []).map((view) => [view.jobId, view]));
    const now = Date.now();
    for (const job of active) {
        const view = views.get(job.jobId);
        if (!view) continue;
        if (view.status === 'unknown') {
            const since = unknownSince.get(job.jobId) ?? now;
            unknownSince.set(job.jobId, since);
            if (now - since > UNKNOWN_GRACE_MS) dismissJob(job.jobId);
            continue;
        }
        unknownSince.delete(job.jobId);
        if (isSettled(view.status)) settle(job, view);
        else job.view = view;
    }
    emit();
};

// A job found after a reload has no label of its own. A queued one's activeText is only "Queued", so name its work.
const queuedLabel = (view: JobView): string => {
    if (view.status === 'queued' && view.workName && view.workName !== 'another task') {
        return `${view.workName.charAt(0).toUpperCase()}${view.workName.slice(1)}…`;
    }
    return view.activeText || view.title || 'Working…';
};

const adoptActive = async (): Promise<void> => {
    if (adoptedAt && Date.now() - adoptedAt < ADOPT_GAP_MS) return;
    adoptedAt = Date.now();
    const body = await get<{ jobs?: JobView[] }>('/api/jobs/active', REQUEST);
    let added = false;
    for (const view of Array.isArray(body?.jobs) ? body.jobs : []) {
        if (!ADOPT_KINDS.has(view.kind) || jobs.some((job) => job.jobId === view.jobId)) continue;
        jobs.push({ jobId: view.jobId, label: queuedLabel(view), startedAt: Date.now(), scope: sessionScope(), view });
        added = true;
    }
    if (added) { persist(); emit(); }
};

const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden';

function schedule(delay: number) {
    if (!running || timer !== undefined) return;
    timer = setTimeout(() => { timer = undefined; void tick(); }, delay);
}

const tick = async (): Promise<void> => {
    if (!running) return;
    if (reading) { readAgain = true; return; } // A push arrived during a read: read once more after it.
    const active = mine().filter((job) => !job.settledAt);
    if (!active.length) return;
    if (!visible()) return; // The return to the page wakes it again.
    noteIndexActivity();
    reading = true;
    try { await readOnce(); } catch { /* Keep the jobs; the next read tries again. */ } finally { reading = false; }
    const left = mine().filter((job) => !job.settledAt);
    if (readAgain) { readAgain = false; if (left.length) { schedule(0); return; } }
    if (left.length) schedule(pollDelay(Date.now() - Math.min(...left.map((job) => job.startedAt)), pushLive));
};

/** Start following. Reads the saved ids once and adopts jobs started elsewhere. Returns the stopper. */
export const startJobTracker = (): (() => void) => {
    load();
    running = true;
    const adopt = () => { void adoptActive().catch(() => { adoptedAt = 0; }).finally(() => schedule(0)); };
    const wake = () => { if (visible()) { adopt(); schedule(0); } };
    // An approved library clean starts a job here or in another tab (the emailed link).
    const unsubscribe = subscribeLibraryChanges((change) => {
        if (change.operation === 'library-cleanup' && change.jobId) trackJob(change.jobId, { label: 'Cleaning your library…' });
    });
    document.addEventListener('visibilitychange', wake);
    window.addEventListener('focus', wake);
    adopt();
    schedule(0);
    emit();
    return () => {
        running = false;
        unsubscribe();
        document.removeEventListener('visibilitychange', wake);
        window.removeEventListener('focus', wake);
        if (timer !== undefined) { clearTimeout(timer); timer = undefined; }
    };
};

/** The push socket went up or down. Up: read rarely. Down: read closely again. */
export const setJobPushLive = (live: boolean): void => {
    if (pushLive === live) return;
    pushLive = live;
    if (live) { nudgeJobs(); return; } // A job may have ended while the socket was down.
    // Down: a wait set for the long safety read must shrink to the close cadence.
    const active = mine().filter((job) => !job.settledAt);
    if (!running || !active.length) return;
    if (timer !== undefined) { clearTimeout(timer); timer = undefined; }
    schedule(pollDelay(Date.now() - Math.min(...active.map((job) => job.startedAt)), false));
};

/** Ask for a read now, for example when a push message says a job changed. */
export const nudgeJobs = (): void => { if (running) { if (timer !== undefined) { clearTimeout(timer); timer = undefined; } schedule(0); } };

/** Tests only: forget everything. */
export const resetJobTrackerForTests = (): void => {
    jobs = []; snapshot = []; callbacks.clear(); unknownSince.clear(); listeners.clear();
    if (timer !== undefined) clearTimeout(timer);
    timer = undefined; running = false; reading = false; loaded = false; adoptedAt = 0; pushLive = false; readAgain = false;
};
