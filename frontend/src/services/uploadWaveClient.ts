import { sessionScope } from './sessionScope';
import { rememberOwnUploadSession } from './ownUploadSessions';
import { getRuntimeConfig } from '../config/appConfig';
import { getUpload, postUpload } from './apiClient';

// Shadow calls are advisory. Live uploads separately require acknowledged
// admission, and discover durable ownership per authenticated library so a
// shared frontend build can continue uploading into legacy libraries.

export const waveLiveEnabled = () => getRuntimeConfig().uploadWaveExecutionEnabled === true
    || import.meta.env.VITE_UPLOAD_WAVE_EXECUTION_ENABLED === 'true';
export const waveShadowEnabled = () => waveLiveEnabled() || import.meta.env.VITE_UPLOAD_WAVE_SHADOW_ENABLED === 'true';
const base = () => `/upload/waves/${waveLiveEnabled() ? 'live' : 'shadow'}`;

// env.js is served stale-while-revalidate, so a tab (or a browser cache entry)
// that predates a deployment which turned wave execution on keeps the old flag
// and sends uploads without wave identity, which a live library rejects. When
// the loaded flag is off, re-read the current env.js before each upload starts.
let runtimeFlagRefresh: Promise<void> | null = null;
export const refreshWaveRuntimeFlag = (): Promise<void> => {
    if (waveLiveEnabled() || typeof window === 'undefined' || !window.__APP_CONFIG__) return Promise.resolve();
    runtimeFlagRefresh ||= (async () => {
        try {
            const response = await fetch('/env.js', { cache: 'reload' });
            if (!response.ok) return;
            if (/uploadWaveExecutionEnabled\s*:\s*true\b/.test(await response.text())) {
                window.__APP_CONFIG__!.uploadWaveExecutionEnabled = true;
            }
        } catch {
            // Best effort: keep the flag this page loaded with.
        } finally {
            runtimeFlagRefresh = null;
        }
    })();
    return runtimeFlagRefresh;
};

const SHADOW_REQUEST_CONFIG = { singleAttempt: true, timeout: 15000 };
const BATCH_REQUEST_CONFIG = { singleAttempt: true, timeout: 120000 };
const protocols = new Map<string, Promise<'live' | 'legacy'>>();
export const waveProtocol = async (): Promise<'live' | 'legacy'> => {
    const scope = sessionScope();
    let pending = protocols.get(scope);
    if (!pending) {
        pending = getUpload<{ protocol: string }>('/upload/waves/protocol', SHADOW_REQUEST_CONFIG).then(result => {
            if (sessionScope() !== scope || !['live', 'legacy'].includes(result.protocol)) {
                throw new Error('Upload library protocol could not be verified.');
            }
            return result.protocol as 'live' | 'legacy';
        }).catch(error => { protocols.delete(scope); throw error; });
        protocols.set(scope, pending);
    }
    return pending;
};

// requestJson throws ApiError; direct Axios shapes remain supported for
// callers/tests that bypass it. Preserve structured application failures.
const waveFailure = (error: unknown) => {
    const failure=error as {status?:number;responseData?:unknown;rawMessage?:string;message?:string;retriable?:boolean;
        response?:{status?:number;data?:unknown}};
    const raw=failure?.response?.data ?? failure?.responseData;
    const body=raw && typeof raw==='object' ? raw as {code?:string;error?:unknown} : undefined;
    return {status:failure?.response?.status ?? failure?.status,body,retriable:failure?.retriable===true,
        message:typeof body?.error==='string' ? body.error : failure?.message};
};

const callShadow = async <T = unknown>(
    path: string, body: unknown | (() => Promise<unknown>), config = SHADOW_REQUEST_CONFIG,
    admission = false,
): Promise<T | null> => {
    if (!waveShadowEnabled()) return null;
    try {
        const scope = sessionScope();
        if (waveLiveEnabled() && await waveProtocol() === 'legacy') return null;
        const payload = typeof body === 'function' ? await body() : body;
        if (sessionScope() !== scope) return null;
        const cleanupDeadline=Date.now()+90_000;
        let contentionRetries=0;
        let cleanupRetries=0;
        let transientRetries=0;
        for (;;) {
            if (sessionScope() !== scope) return null;
            try { return await postUpload<T>(path, payload, config); }
            catch (error) {
                const failure=waveFailure(error);
                const contention=failure.status===409 && (failure.body?.code==='wave_mutation_contention'
                    || failure.body?.error==='Concurrent wave mutation; retry the request');
                const cleanupBusy=failure.status===409 && failure.body?.code==='wave_artifact_cleanup_busy';
                if (cleanupBusy) {
                    const remaining=cleanupDeadline-Date.now();
                    if (remaining<=0) throw error;
                    const delay=Math.min(remaining,5000,1000*2**Math.min(++cleanupRetries,3));
                    await new Promise(resolve => setTimeout(resolve,delay));
                    continue;
                }
                // Live session open and item registration are idempotent by
                // stable session/item identity. A timeout may mean the server
                // committed but its response was lost, so replay the exact
                // payload rather than forcing the user to restart admission.
                const transientAdmission=admission && (failure.retriable
                    || failure.body?.code==='wave_admission_retry'
                    || [502,503,504].includes(failure.status || 0));
                if (transientAdmission && transientRetries<3) {
                    const delay=750*2**transientRetries++ + Math.random()*250;
                    await new Promise(resolve => setTimeout(resolve,delay));
                    continue;
                }
                if (!contention || contentionRetries>=3) throw error;
                await new Promise(resolve => setTimeout(resolve,250*2**contentionRetries++ + Math.random()*250));
            }
        }
    } catch (err) {
        // Live admission is required for bytes to start. Keep the server's
        // reason instead of turning a library/session failure into a generic
        // error on every selected file. Outcome reporting remains best effort.
        if (admission && waveLiveEnabled()) {
            const failure=waveFailure(err);
            throw Object.assign(new Error(`Upload admission failed: ${failure.message || 'Unable to contact the upload service.'}`),
                {status:failure.status,code:failure.body?.code});
        }
        // Best-effort diagnostics only -- never surfaced to the user and
        // never thrown into the real upload path's callers.
        if (typeof console !== 'undefined' && console.debug) {
            console.debug('[uploadWaveClient] shadow call failed (ignored)', path, err);
        }
        return null;
    }
};

// Persisted file keys include separators and filenames. Hash their complete
// stable identity for transport; never truncate or modify the upload checkpoint.
export const wireItemId = async (key: string): Promise<string> => {
    const bytes = new TextEncoder().encode(key);
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
};

export interface WaveShadowItem {
    itemId: string;
    filename: string;
}

export type WaveShadowOutcome = 'accepted' | 'duplicate' | 'cancelled' | 'failed';

// Keep admission comfortably below the backend's 2,000-item request limit.
// A live upload registers its pending manifest in these pages before starting
// workers; per-init registration remains an idempotent fallback for resumes
// and files added after that pass.
export const WAVE_REGISTER_MAX_BATCH = 1000;
export const WAVE_RESOLVE_MAX_BATCH = 100;

export const openWaveShadowSession = (sessionId: string, declaredCount: number, resumedFromSessionId?: string) => {
    rememberOwnUploadSession(sessionId);
    return callShadow<{ waveId: string; manifestRevision: string; state?: string; resumedFromSessionId?: string; leaseActive?: boolean; leaseExpiresAt?: number; serverNow?: number }>(
        `${base()}/sessions`,
        { sessionId, declaredCount, ...(resumedFromSessionId ? { resumedFromSessionId } : {}) },
        SHADOW_REQUEST_CONFIG, true,
    );
};

export const registerWaveShadowItems = (sessionId: string, items: WaveShadowItem[]) =>
    callShadow<{ manifestRevision: string; registeredCount: number }>(
        `${base()}/sessions/${encodeURIComponent(sessionId)}/items`,
        async () => ({ items: await Promise.all(items.map(async item => ({
            ...item, itemId: await wireItemId(item.itemId),
        }))) }),
        BATCH_REQUEST_CONFIG,
        true,
    );

export interface WaveShadowResolution {
    itemId: string;
    outcome: WaveShadowOutcome;
    filename?: string;
}

// adoptedItems lists failed/cancelled reports the server resolved as members
// instead, because it already stores those exact bytes.
export interface WaveAdoptedItem { itemId: string; outcome: 'accepted' | 'duplicate'; filename: string }

export const resolveWaveShadowItems = (sessionId: string, items: WaveShadowResolution[]) =>
    callShadow<{ manifestRevision: string; state?: string; adoptedItems?: WaveAdoptedItem[] }>(
        `${base()}/sessions/${encodeURIComponent(sessionId)}/resolve-batch`,
        async () => ({ items: await Promise.all(items.map(async item => ({
            ...item, itemId: await wireItemId(item.itemId),
        }))) }),
        BATCH_REQUEST_CONFIG,
    );

export const resolveWaveShadowItem = (
    sessionId: string,
    itemId: string,
    outcome: WaveShadowOutcome,
    filename?: string,
) =>
    callShadow<{ manifestRevision: string }>(
        `${base()}/sessions/${encodeURIComponent(sessionId)}/resolve`,
        async () => ({ itemId: await wireItemId(itemId), outcome, filename }),
    );

export const closeWaveShadowSession = (sessionId: string, manifestRevision: string, closeId: string) =>
    callShadow<{ state: string }>(
        `${base()}/sessions/${encodeURIComponent(sessionId)}/close`,
        { manifestRevision, closeId },
    );

export interface WaveDiscardResult {
    manifestRevision: string; state: string; abandonmentNeedsMore?: boolean; resumedFromSessionId?: string;
}

export const discardWaveSession = (sessionId: string, resumedFromSessionId?: string) =>
    callShadow<WaveDiscardResult>(`${base()}/sessions/${encodeURIComponent(sessionId)}/discard`,
        {reason:'User discarded the paused upload', ...(resumedFromSessionId ? {resumedFromSessionId} : {})},
        BATCH_REQUEST_CONFIG,true);

export const abandonWaveShadowSession = (sessionId: string, manifestRevision?: string) =>
    callShadow<WaveDiscardResult>(
        `${base()}/sessions/${encodeURIComponent(sessionId)}/abandon`,
        { ...(manifestRevision ? {manifestRevision} : {}), reason: 'User discarded the paused upload' }, BATCH_REQUEST_CONFIG, true,
    );

// Reuse the existing heartbeat transport; the authenticated library is resolved
// on the server. Old servers remain compatible until the full rollout finishes.
export const renewUploadWaveLease = async (sessionId: string) => {
    const scope = sessionScope();
    const result = await postUpload<{ leaseActive?: boolean; leaseExpiresAt?: number; serverNow?: number }>(
        '/upload/transfer-heartbeat', { waveSessionId: sessionId }, SHADOW_REQUEST_CONFIG);
    if (scope !== sessionScope()) throw new Error('Upload library changed.');
    return result;
};
