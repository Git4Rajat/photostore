// "Waking up the server" state: the one source every waking surface reads.
//
// The backend apps scale to zero on Azure Container Apps, and the first request
// after an idle period can sit for about 30 s while a replica starts. Nothing
// fails in that window (the request is just pending), so the UI looks frozen.
//
// The main API is probed with /health at page load, and again whenever a
// request to it has been pending for a while. A slow request alone says nothing
// (a large preview on a warm server is slow too): only when the probe itself
// gets no ready answer in time does an "episode" start, with these phases:
//
//   counting (0-30 s) -> overtime (30-90 s) -> failed (90 s+, probably broken)
//
// ending in `ready` (a short confirmation) and back to `idle`. A warm server
// answers before SHOW_AFTER_MS, so nothing is ever shown for it.
// Framework-agnostic, like backendStatus.

export type WakingPhase = 'idle' | 'counting' | 'overtime' | 'ready' | 'failed' | 'offline';

export interface WakingSnapshot {
    phase: WakingPhase;
    /** When the wait began (ms since epoch); the countdown is measured from it. */
    startedAt: number;
}

type Listener = () => void;

export const COUNTDOWN_SECONDS = 30;
const SLOW_REQUEST_MS = 1500;
const SHOW_AFTER_MS = 1500;
// How long a probe must have gone unanswered. A warm server, even a busy one,
// answers /health inside this.
const PROBE_GRACE_MS = 2000;
// An app that answered a request this recently cannot have scaled to zero (its
// cooldown is minutes), so slowness now is load, not a boot.
const RECENT_ANSWER_MS = 60000;
const FAILED_AFTER_MS = 90000;
// Long enough that a probe held by the ingress during a cold start is answered
// the moment the replica is up, instead of being aborted and sent again.
const PROBE_TIMEOUT_MS = 8000;
const REPROBE_DELAY_MS = 1500;
const FAILED_REPROBE_DELAY_MS = 10000;
const MIN_SHOWN_MS = 1000;
const READY_BEAT_MS = 800;

interface Origin {
    pending: number;
    probing: boolean;
    since: number;
    /** When a real request was last answered; 0 if none yet. */
    answeredAt: number;
    healthUrl: string;
    /** Cuts the current pause between probes short. */
    nudge: (() => void) | null;
}

const origins = new Map<string, Origin>();
const unready = new Set<string>();
const listeners = new Set<Listener>();
const IDLE: WakingSnapshot = { phase: 'idle', startedAt: 0 };
let snapshot: WakingSnapshot = IDLE;
let shownAt = 0;
let phaseTimers: ReturnType<typeof setTimeout>[] = [];
let endTimer: ReturnType<typeof setTimeout> | null = null;
let generation = 0;

const publish = (phase: WakingPhase, startedAt = snapshot.startedAt) => {
    if (phase === snapshot.phase && startedAt === snapshot.startedAt) {
        return;
    }
    snapshot = phase === 'idle' ? IDLE : { phase, startedAt };
    listeners.forEach((listener) => {
        try {
            listener();
        } catch {
            // A misbehaving subscriber must never break propagation.
        }
    });
};

export const subscribeBackendWaking = (listener: Listener): (() => void) => {
    listeners.add(listener);
    return () => {
        listeners.delete(listener);
    };
};

export const getBackendWakingSnapshot = (): WakingSnapshot => snapshot;

const clearTimers = () => {
    phaseTimers.forEach(clearTimeout);
    phaseTimers = [];
    if (endTimer !== null) {
        clearTimeout(endTimer);
        endTimer = null;
    }
};

const startCountdown = (startedAt: number) => {
    clearTimers();
    shownAt = Date.now();
    const elapsed = shownAt - startedAt;
    const overtimeAfter = COUNTDOWN_SECONDS * 1000;
    publish(elapsed < overtimeAfter ? 'counting' : elapsed < FAILED_AFTER_MS ? 'overtime' : 'failed', startedAt);
    if (elapsed < overtimeAfter) {
        phaseTimers.push(setTimeout(() => publish('overtime'), overtimeAfter - elapsed));
    }
    if (elapsed < FAILED_AFTER_MS) {
        phaseTimers.push(setTimeout(() => publish('failed'), FAILED_AFTER_MS - elapsed));
    }
};

const markUnready = (baseUrl: string, since: number) => {
    unready.add(baseUrl);
    if (snapshot.phase === 'idle' || snapshot.phase === 'ready') {
        startCountdown(since);
    }
};

const markReady = (baseUrl: string) => {
    unready.delete(baseUrl);
    if (unready.size > 0 || snapshot.phase === 'idle' || snapshot.phase === 'ready') {
        return;
    }
    clearTimers();
    endTimer = setTimeout(() => {
        publish('ready');
        endTimer = setTimeout(() => publish('idle'), READY_BEAT_MS);
    }, Math.max(0, MIN_SHOWN_MS - (Date.now() - shownAt)));
};

// Nothing is waiting on this origin any more. A "server isn't answering" message
// stays, so the next request does not restart the countdown and look like a boot.
const giveUp = (baseUrl: string) => {
    if (snapshot.phase === 'failed') {
        return;
    }
    unready.delete(baseUrl);
    if (unready.size === 0 && snapshot.phase !== 'idle' && snapshot.phase !== 'ready') {
        clearTimers();
        publish('idle');
    }
};

// Resolves true iff the app itself answered. A gateway error means there is
// still no warm replica behind the ingress.
const probeHealth = async (url: string): Promise<boolean> => {
    if (typeof fetch !== 'function') {
        return true;
    }
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS) : null;
    try {
        const response = await fetch(url, {
            method: 'GET',
            cache: 'no-store',
            credentials: 'omit',
            signal: controller?.signal,
        });
        return response.status < 500;
    } catch {
        return false;
    } finally {
        if (timer !== null) {
            clearTimeout(timer);
        }
    }
};

const isOffline = (): boolean => typeof navigator !== 'undefined' && navigator.onLine === false;

const waitForOnline = () => new Promise<void>((resolve) => {
    window.addEventListener('online', () => resolve(), { once: true });
});

const pause = (origin: Origin, ms: number) => new Promise<void>((resolve) => {
    const timer = setTimeout(resolve, ms);
    origin.nudge = () => {
        clearTimeout(timer);
        resolve();
    };
});

const getOrigin = (baseUrl: string): Origin => {
    let origin = origins.get(baseUrl);
    if (!origin) {
        origin = { pending: 0, probing: false, since: 0, answeredAt: 0, healthUrl: `${baseUrl.replace(/\/+$/, '')}/health`, nudge: null };
        origins.set(baseUrl, origin);
    }
    return origin;
};

// Probe until the app answers, or until no request is waiting on it. `force`
// runs the loop without pending requests (the boot check and Retry).
const runProbeLoop = async (baseUrl: string, since: number, force: boolean) => {
    const origin = getOrigin(baseUrl);
    if (origin.probing) {
        return;
    }
    origin.probing = true;
    origin.since = since;
    const run = generation;
    const wanted = () => run === generation && (force || origin.pending > 0);
    const showTimer = setTimeout(() => {
        if (wanted() && !isOffline() && Date.now() - origin.answeredAt >= RECENT_ANSWER_MS) {
            markUnready(baseUrl, origin.since);
        }
    }, Math.max(PROBE_GRACE_MS, since + SHOW_AFTER_MS - Date.now()));
    try {
        for (;;) {
            if (isOffline()) {
                unready.add(baseUrl);
                clearTimers();
                shownAt = Date.now();
                publish('offline', Date.now());
                await waitForOnline();
                if (run !== generation) {
                    return;
                }
                origin.since = Date.now();
                startCountdown(origin.since);
            }
            const answered = await probeHealth(origin.healthUrl);
            if (run !== generation) {
                return;
            }
            if (answered) {
                markReady(baseUrl);
                return;
            }
            if (!wanted()) {
                giveUp(baseUrl);
                return;
            }
            const failed = Date.now() - origin.since >= FAILED_AFTER_MS;
            if (failed && origin.pending === 0) {
                return;
            }
            await pause(origin, failed ? FAILED_REPROBE_DELAY_MS : REPROBE_DELAY_MS);
        }
    } finally {
        clearTimeout(showTimer);
        origin.probing = false;
    }
};

// Wraps one logical request (including its retries). Returns the function to
// call when it finishes, saying whether the app answered it.
export const beginBackendWatch = (baseUrl: string): ((answered?: boolean) => void) => {
    const origin = getOrigin(baseUrl);
    const since = Date.now();
    origin.pending += 1;
    // One timer per request: an older request still pending (an upload, a long
    // export) must not stop a later one from noticing that the app went to sleep.
    const slowTimer = setTimeout(() => void runProbeLoop(baseUrl, since, false), SLOW_REQUEST_MS);
    let finished = false;
    return (answered = false) => {
        if (finished) {
            return;
        }
        finished = true;
        if (answered) {
            origin.answeredAt = Date.now();
        }
        clearTimeout(slowTimer);
        origin.pending -= 1;
        // A probe loop that is running settles this itself.
        if (origin.pending === 0 && !origin.probing) {
            giveUp(baseUrl);
        }
    };
};

/** `fetch` for API calls that do not go through httpClient, so they are watched too. */
export const watchedFetch = async (url: string, init?: RequestInit): Promise<Response> => {
    const base = new URL(url, window.location.href).origin;
    const finish = beginBackendWatch(base);
    try {
        const response = await fetch(url, init);
        finish(response.status < 500);
        return response;
    } finally {
        finish();
    }
};

// At page load: if the main API does not answer quickly, say so before the
// first request has even been sent. `since` is when the page started loading.
export const checkBackendAtBoot = (baseUrl: string, since = Date.now()) => {
    void runProbeLoop(baseUrl, since, true);
};

/** The "Try again" button: count from 30 again and probe at once. */
export const retryBackendWaking = () => {
    if (snapshot.phase !== 'failed') {
        return;
    }
    const now = Date.now();
    startCountdown(now);
    unready.forEach((baseUrl) => {
        const origin = getOrigin(baseUrl);
        origin.since = now;
        if (origin.probing) {
            origin.nudge?.();
        } else {
            void runProbeLoop(baseUrl, now, true);
        }
    });
};

if (typeof window !== 'undefined') {
    window.addEventListener('offline', () => {
        if (snapshot.phase === 'counting' || snapshot.phase === 'overtime' || snapshot.phase === 'failed') {
            clearTimers();
            publish('offline');
            origins.forEach((origin) => origin.nudge?.());
        }
    });
}

// Test helper.
export const resetBackendWakingForTests = () => {
    generation += 1;
    origins.forEach((origin) => origin.nudge?.());
    origins.clear();
    unready.clear();
    clearTimers();
    snapshot = IDLE;
};
