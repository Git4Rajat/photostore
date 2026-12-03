import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
    beginBackendWatch,
    checkBackendAtBoot,
    getBackendWakingSnapshot,
    resetBackendWakingForTests,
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
        expect(getBackendWakingSnapshot()).toBe(false);
        finish();
    });

    it('shows waking when a slow request meets an unresponsive backend, and clears when it finishes', async () => {
        vi.stubGlobal('fetch', hangingFetch());
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(2000 + 2100);
        expect(getBackendWakingSnapshot()).toBe(true);
        finish();
        await vi.advanceTimersByTimeAsync(4000);
        expect(getBackendWakingSnapshot()).toBe(false);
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
        expect(getBackendWakingSnapshot()).toBe(true);
        up = true;
        await vi.advanceTimersByTimeAsync(4000);
        expect(getBackendWakingSnapshot()).toBe(false);
        finish();
    });

    it('treats gateway 503 as not answering', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 503 })));
        const finish = beginBackendWatch(BASE);
        await vi.advanceTimersByTimeAsync(2100);
        expect(getBackendWakingSnapshot()).toBe(true);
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
        expect(getBackendWakingSnapshot()).toBe(true);
        up = true;
        await vi.advanceTimersByTimeAsync(4000);
        expect(getBackendWakingSnapshot()).toBe(false);
    });
});
