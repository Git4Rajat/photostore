import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
    beginBackendWatch,
    checkBackendAtBoot,
    getBackendWakingSnapshot,
    resetBackendWakingForTests,
    retryBackendWaking,
} from './backendWaking';

const BASE = 'https://api.example.test';

// A health endpoint that never answers until released, honouring the abort signal.
const hangingFetch = () =>
    vi.fn((_url: string, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => reject(new Error('aborted')));
        }));

describe('backendWaking', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        resetBackendWakingForTests();
    });

    afterEach(() => {
        vi.useRealTimers();
        vi.unstubAllGlobals();
    });

    it('stays quiet when a slow request is answered by a healthy backend', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response('ok', { status: 200 })));
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(2500);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
        finish();
    });

    it('shows waking when a slow request meets an unresponsive backend, and clears when it finishes', async () => {
        vi.stubGlobal('fetch', hangingFetch());
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(2000 + 2100);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        finish();
        // The probe in flight runs to its own timeout before the notice leaves.
        await vi.advanceTimersByTimeAsync(12000);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
    });

    it('clears once the backend starts answering', async () => {
        let up = false;
        vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) =>
            up
                ? Promise.resolve(new Response('ok', { status: 200 }))
                : new Promise<Response>((_resolve, reject) => {
                    init?.signal?.addEventListener('abort', () => reject(new Error('aborted')));
                })));
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(2000 + 2100);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        up = true;
        await vi.advanceTimersByTimeAsync(12000);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
        finish();
    });

    it('treats gateway 503 as not answering', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 503 })));
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(3600);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        finish();
    });

    it('never probes for fast requests', async () => {
        const fetchMock = vi.fn(async () => new Response('ok', { status: 200 }));
        vi.stubGlobal('fetch', fetchMock);
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(500);
        finish();
        await vi.advanceTimersByTimeAsync(5000);
        expect(fetchMock).not.toHaveBeenCalled();
    });

    it('boot check shows waking without any request and clears on answer', async () => {
        let up = false;
        vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) =>
            up
                ? Promise.resolve(new Response('ok', { status: 200 }))
                : new Promise<Response>((_resolve, reject) => {
                    init?.signal?.addEventListener('abort', () => reject(new Error('aborted')));
                })));
        checkBackendAtBoot(BASE);
        await vi.advanceTimersByTimeAsync(2100);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        up = true;
        await vi.advanceTimersByTimeAsync(12000);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
    });

    it('counts, runs over, then says the server is not answering, and Retry counts again', async () => {
        vi.stubGlobal('fetch', hangingFetch());
        checkBackendAtBoot(BASE);
        await vi.advanceTimersByTimeAsync(1900);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
        await vi.advanceTimersByTimeAsync(200);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        await vi.advanceTimersByTimeAsync(29000);
        expect(getBackendWakingSnapshot().phase).toBe('overtime');
        await vi.advanceTimersByTimeAsync(60000);
        expect(getBackendWakingSnapshot().phase).toBe('failed');
        retryBackendWaking();
        expect(getBackendWakingSnapshot().phase).toBe('counting');
    });

    it('confirms ready briefly before leaving', async () => {
        let up = false;
        vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: up ? 200 : 503 })));
        checkBackendAtBoot(BASE);
        await vi.advanceTimersByTimeAsync(2100);
        up = true;
        await vi.advanceTimersByTimeAsync(1500);
        expect(getBackendWakingSnapshot().phase).toBe('ready');
        await vi.advanceTimersByTimeAsync(1000);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
    });

    it('still notices a sleeping app while an older request is pending', async () => {
        let up = true;
        vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: up ? 200 : 503 })));
        const older = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(5000);
        up = false;
        const later = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(3600);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        older();
        later();
    });

    it('gives the health check time to answer before counting', async () => {
        vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => {
            setTimeout(() => resolve(new Response('ok', { status: 200 })), 1800);
        })));
        const finish = beginBackendWatch(BASE);
        const seen: string[] = [];
        for (let step = 0; step < 60; step += 1) {
            await vi.advanceTimersByTimeAsync(100);
            seen.push(getBackendWakingSnapshot().phase);
        }
        expect(new Set(seen)).toEqual(new Set(['idle']));
        finish(true);
    });

    it('does not count for a slow request just after the app answered another', async () => {
        vi.stubGlobal('fetch', hangingFetch());
        beginBackendWatch(BASE)(true);
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(10000);
        expect(getBackendWakingSnapshot().phase).toBe('idle');
        finish(true);
    });

    it('counts again once the app has been quiet long enough to sleep', async () => {
        vi.stubGlobal('fetch', hangingFetch());
        beginBackendWatch(BASE)(true);
        await vi.advanceTimersByTimeAsync(10 * 60000);
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(4100);
        expect(getBackendWakingSnapshot().phase).toBe('counting');
        finish();
    });
});
