// "Waking up the server" detector.
//
// The backend apps scale to zero on Azure Container Apps, and the first request
// after an idle period can sit for 13-40 s while a replica starts. Nothing fails
// in that window (the request is just pending), so backendStatus -- which only
// reacts to terminal failures -- never fires and the UI looks frozen.
//
// This tracker watches in-flight requests per API origin. When one has been
// pending for a while it probes that origin's /health with a short timeout: a
// quick answer means the request is merely slow (a big payload), no answer means
// the app is starting. It keeps probing until the app answers or nothing is
// waiting on it any more. Framework-agnostic, like backendStatus.

type Listener = () => void;

const SLOW_REQUEST_MS = 2000;
const PROBE_TIMEOUT_MS = 2000;
const REPROBE_DELAY_MS = 1500;

interface Origin {
    pending: number;
    slowTimer: ReturnType<typeof setTimeout> | null;
    probing: boolean;
    healthUrl: string;
}

const origins = new Map<string, Origin>();
const waking = new Set<string>();
const listeners = new Set<Listener>();
let snapshot = false;

const emit = () => {
    const next = waking.size > 0;
    if (next === snapshot) {
        return;
    }
    snapshot = next;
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

export const getBackendWakingSnapshot = (): boolean => snapshot;

const healthUrlFor = (baseUrl: string): string => `${baseUrl.replace(/\/+$/, '')}/health`;

// Resolves true iff the app itself answered (a gateway 502/503/504 means there
// is still no warm replica behind the ingress).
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
        return response.status !== 502 && response.status !== 503 && response.status !== 504;
    } catch {
        return false;
    } finally {
        if (timer !== null) {
            clearTimeout(timer);
        }
    }
};

const getOrigin = (baseUrl: string): Origin => {
    let origin = origins.get(baseUrl);
    if (!origin) {
        origin = { pending: 0, slowTimer: null, probing: false, healthUrl: healthUrlFor(baseUrl) };
        origins.set(baseUrl, origin);
    }
    return origin;
};

// Probe until the app answers or, once it is known to be starting, until no
// request is waiting on it. `force` runs the probe loop without pending requests
// (the boot check).
const runProbeLoop = async (baseUrl: string, force: boolean) => {
    const origin = getOrigin(baseUrl);
    if (origin.probing) {
        return;
    }
    origin.probing = true;
    try {
        for (;;) {
            const answered = await probeHealth(origin.healthUrl);
            if (answered) {
                waking.delete(baseUrl);
                break;
            }
            if (origin.pending === 0 && !force) {
                waking.delete(baseUrl);
                break;
            }
            waking.add(baseUrl);
            emit();
            await new Promise<void>((resolve) => setTimeout(resolve, REPROBE_DELAY_MS));
        }
    } finally {
        origin.probing = false;
        emit();
    }
};

// Wraps one logical request (including its retries). Returns the function to
// call when it finishes.
export const beginBackendWatch = (baseUrl: string): (() => void) => {
    const origin = getOrigin(baseUrl);
    origin.pending += 1;
    if (origin.pending === 1 && origin.slowTimer === null && !origin.probing) {
        origin.slowTimer = setTimeout(() => {
            origin.slowTimer = null;
            if (origin.pending > 0) {
                void runProbeLoop(baseUrl, false);
            }
        }, SLOW_REQUEST_MS);
    }
    let finished = false;
    return () => {
        if (finished) {
            return;
        }
        finished = true;
        origin.pending -= 1;
        if (origin.pending === 0) {
            if (origin.slowTimer !== null) {
                clearTimeout(origin.slowTimer);
                origin.slowTimer = null;
            }
            // Nothing is waiting on this app any more.
            if (!origin.probing) {
                waking.delete(baseUrl);
                emit();
            }
        }
    };
};

// At page load: if the main API does not answer quickly, say so before the
// first request has even been sent.
export const checkBackendAtBoot = (baseUrl: string) => {
    void runProbeLoop(baseUrl, true);
};

// Test helper.
export const resetBackendWakingForTests = () => {
    origins.forEach((origin) => {
        if (origin.slowTimer !== null) {
            clearTimeout(origin.slowTimer);
        }
    });
    origins.clear();
    waking.clear();
    snapshot = false;
};
