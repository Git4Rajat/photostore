import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ get: vi.fn() }));
const sink = vi.hoisted(() => ({ publishNotification: vi.fn() }));
vi.mock('./apiClient', () => ({ get: api.get }));
vi.mock('./notificationSink', () => sink);
vi.mock('./sessionScope', () => ({ sessionScope: () => 'scope-a' }));
const demand = vi.hoisted(() => ({ noteIndexActivity: vi.fn() }));
vi.mock('./indexDemand', () => demand);

import {
    dismissJob, getJobsSnapshot, jobsInScope, nudgeJobs, pollDelay, resetJobTrackerForTests, setJobPushLive, startJobTracker, trackJob,
} from './jobTracker';
import { publishLibraryChange } from './libraryChanges';

const view = (extra: object) => ({ jobId: 'j1', status: 'running', kind: 'bulk_mutation', title: 'Photos moved to trash', message: '3000 photos moved to Recently Deleted.', activeText: 'Deleting 3000 photos… 40%', ...extra });
const flush = async () => { await vi.advanceTimersByTimeAsync(0); await vi.advanceTimersByTimeAsync(0); };

beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    resetJobTrackerForTests();
    api.get.mockReset();
    sink.publishNotification.mockReset();
    demand.noteIndexActivity.mockReset();
    api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active') ? { jobs: [] } : { jobs: [view({})] }));
});
afterEach(() => { vi.useRealTimers(); });

describe('job tracker', () => {
    it('reads a tracked job by id and keeps its live view', async () => {
        const stop = startJobTracker();
        trackJob('j1', { label: 'Deleting 3000 photos…' });
        await flush();
        expect(api.get).toHaveBeenCalledWith('/api/jobs?ids=j1', expect.anything());
        expect(getJobsSnapshot()[0].view?.activeText).toBe('Deleting 3000 photos… 40%');
        stop();
    });

    it('calls back once when the job ends, and stops reading', async () => {
        const onSettled = vi.fn();
        const stop = startJobTracker();
        trackJob('j1', { label: 'x', onSettled });
        await flush();
        api.get.mockImplementation(async () => ({ jobs: [view({ status: 'done', activeText: '' })] }));
        await vi.advanceTimersByTimeAsync(5_000);
        expect(onSettled).toHaveBeenCalledTimes(1);
        const reads = api.get.mock.calls.length;
        await vi.advanceTimersByTimeAsync(60_000);
        expect(api.get.mock.calls.length).toBe(reads);
        expect(getJobsSnapshot()[0].settledAt).toBeTruthy();
        stop();
    });

    it('puts a result in the bell only when asked', async () => {
        const stop = startJobTracker();
        api.get.mockImplementation(async () => ({ jobs: [view({ jobId: 'a', status: 'done', title: 'Find more faces finished', message: 'Added 4 matching faces.' }), view({ jobId: 'b', status: 'done' })] }));
        trackJob('a', { label: 'x', notify: true });
        trackJob('b', { label: 'y' });
        await flush();
        expect(sink.publishNotification).toHaveBeenCalledTimes(1);
        expect(sink.publishNotification).toHaveBeenCalledWith('Find more faces finished', 'Added 4 matching faces.');
        stop();
    });

    it('treats a partial job as ended', async () => {
        const onSettled = vi.fn();
        const stop = startJobTracker();
        api.get.mockImplementation(async () => ({ jobs: [view({ status: 'partial', failedItems: 12 })] }));
        trackJob('j1', { label: 'x', onSettled });
        await flush();
        expect(onSettled).toHaveBeenCalledWith(expect.objectContaining({ status: 'partial', failedItems: 12 }));
        stop();
    });

    it('keeps active ids across a refresh but not finished ones', async () => {
        const stop = startJobTracker();
        trackJob('j1', { label: 'Deleting…' });
        await flush();
        stop();
        resetJobTrackerForTests();
        expect(getJobsSnapshot().map((job) => job.jobId)).toEqual(['j1']);
        expect(getJobsSnapshot()[0].label).toBe('Deleting…');
    });

    it('drops an id the server never knows after the grace time', async () => {
        const stop = startJobTracker();
        api.get.mockImplementation(async () => ({ jobs: [view({ status: 'unknown' })] }));
        trackJob('j1', { label: 'x' });
        await flush();
        expect(getJobsSnapshot()).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(5_000 * 14);
        expect(getJobsSnapshot()).toHaveLength(0);
        stop();
    });

    it('adopts only the kinds that have no card of their own', async () => {
        api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active')
            ? { jobs: [view({ jobId: 'del', kind: 'bulk_mutation' }), view({ jobId: 'idx', kind: 'index_build' }), view({ jobId: 'up', kind: 'upload_wave' })] }
            : { jobs: [] }));
        const stop = startJobTracker();
        await flush();
        expect(getJobsSnapshot().map((job) => job.jobId)).toEqual(['del']);
        stop();
    });

    it('follows a library clean as soon as it is approved', async () => {
        api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active') ? { jobs: [] } : { jobs: [view({ jobId: 'c1', kind: 'library_clean' })] }));
        const stop = startJobTracker();
        await flush();
        publishLibraryChange('library-cleanup', [], { jobId: 'c1', notifyCurrentTab: true });
        await flush();
        expect(getJobsSnapshot().map((job) => job.jobId)).toEqual(['c1']);
        stop();
    });

    it('looks for jobs started elsewhere again on return to the page', async () => {
        api.get.mockImplementation(async () => ({ jobs: [] }));
        const stop = startJobTracker();
        await flush();
        api.get.mockImplementation(async () => ({ jobs: [view({ jobId: 'c2', kind: 'library_clean' })] }));
        await vi.advanceTimersByTimeAsync(31_000);
        window.dispatchEvent(new Event('focus'));
        await flush();
        expect(getJobsSnapshot().map((job) => job.jobId)).toEqual(['c2']);
        stop();
    });

    it('keeps another library apart', async () => {
        const stop = startJobTracker();
        trackJob('j1', { label: 'x' });
        const all = getJobsSnapshot();
        expect(jobsInScope([...all, { jobId: 'other', label: 'y', startedAt: 0, scope: 'scope-b' }]).map((job) => job.jobId)).toEqual(['j1']);
        stop();
    });

    it('keeps the job when a read fails and tries again', async () => {
        const stop = startJobTracker();
        api.get.mockRejectedValueOnce(new Error('offline'));
        trackJob('j1', { label: 'x' });
        await flush();
        expect(getJobsSnapshot()).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(5_000);
        expect(api.get.mock.calls.filter(([url]) => String(url).startsWith('/api/jobs?ids=')).length).toBeGreaterThan(1);
        stop();
    });

    it('does not read while the page is hidden', async () => {
        const stop = startJobTracker();
        Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
        trackJob('j1', { label: 'x' });
        await flush();
        expect(api.get.mock.calls.some(([url]) => String(url).startsWith('/api/jobs?ids='))).toBe(false);
        Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
        await flush();
        expect(api.get.mock.calls.some(([url]) => String(url).startsWith('/api/jobs?ids='))).toBe(true);
        stop();
    });

    it('slows the read as a job ages', () => {
        expect(pollDelay(0)).toBe(5_000);
        expect(pollDelay(3 * 60_000)).toBe(15_000);
        expect(pollDelay(20 * 60_000)).toBe(30_000);
    });

    it('lets a person dismiss a job', () => {
        trackJob('j1', { label: 'x' });
        dismissJob('j1');
        expect(getJobsSnapshot()).toHaveLength(0);
    });

    it('reads rarely while the push socket is up, and at once when a push arrives', async () => {
        const stop = startJobTracker();
        setJobPushLive(true);
        trackJob('j1', { label: 'x' });
        await flush();
        const idReads = () => api.get.mock.calls.filter(([url]) => String(url).startsWith('/api/jobs?ids=')).length;
        const first = idReads();
        await vi.advanceTimersByTimeAsync(30_000);
        expect(idReads()).toBe(first); // the safety read is a minute away
        nudgeJobs();
        await flush();
        expect(idReads()).toBe(first + 1);
        await vi.advanceTimersByTimeAsync(60_000);
        expect(idReads()).toBe(first + 2);
        stop();
    });

    it('goes back to close reads when the socket drops, and reads once when it returns', async () => {
        const stop = startJobTracker();
        trackJob('j1', { label: 'x' });
        await flush();
        const idReads = () => api.get.mock.calls.filter(([url]) => String(url).startsWith('/api/jobs?ids=')).length;
        setJobPushLive(true);
        await flush();
        const afterUp = idReads();
        setJobPushLive(false);
        await vi.advanceTimersByTimeAsync(5_000);
        expect(idReads()).toBeGreaterThan(afterUp);
        stop();
    });

    it('reads again after a push that arrives during a read', async () => {
        const stop = startJobTracker();
        setJobPushLive(true);
        let release: () => void = () => undefined;
        api.get.mockImplementation((url: string) => (url.startsWith('/api/jobs/active') ? Promise.resolve({ jobs: [] })
            : new Promise((resolve) => { release = () => resolve({ jobs: [view({})] }); })));
        trackJob('j1', { label: 'x' });
        await flush();
        nudgeJobs();
        await flush();
        const idReads = () => api.get.mock.calls.filter(([url]) => String(url).startsWith('/api/jobs?ids=')).length;
        const during = idReads();
        release();
        await flush();
        await flush();
        expect(idReads()).toBe(during + 1);
        stop();
    });

    it('keeps the push socket wanted while a job is followed', async () => {
        const stop = startJobTracker();
        trackJob('j1', { label: 'x' });
        await flush();
        expect(demand.noteIndexActivity).toHaveBeenCalled();
        stop();
    });

    it('uses the long safety delay only with the socket up', () => {
        expect(pollDelay(0, true)).toBe(60_000);
        expect(pollDelay(0, false)).toBe(5_000);
    });
});
