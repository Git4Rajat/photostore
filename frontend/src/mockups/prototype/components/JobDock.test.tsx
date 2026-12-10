import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('../../../services/apiClient', () => ({ get: api.get }));
vi.mock('../../../services/notificationSink', () => ({ publishNotification: vi.fn() }));
vi.mock('../../../services/sessionScope', () => ({ sessionScope: () => 'scope-a' }));

import JobDock from './JobDock';
import { resetJobTrackerForTests, trackJob } from '../../../services/jobTracker';

const view = (extra: object) => ({ jobId: 'j1', status: 'running', kind: 'bulk_mutation', title: 'Photos moved to trash', message: '3000 photos moved to Recently Deleted.', activeText: 'Deleting 3000 photos… 40%', percent: 40, ...extra });

beforeEach(() => { localStorage.clear(); resetJobTrackerForTests(); api.get.mockReset(); });
afterEach(() => { cleanup(); resetJobTrackerForTests(); });

describe('JobDock', () => {
    it('shows nothing when no job is followed', () => {
        api.get.mockResolvedValue({ jobs: [] });
        const { container } = render(<JobDock />);
        expect(container.querySelector('.jd-list')).toBeNull();
    });

    it('shows the running text and a progress bar', async () => {
        api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active') ? { jobs: [] } : { jobs: [view({})] }));
        render(<JobDock />);
        await act(async () => { trackJob('j1', { label: 'Deleting 3000 photos…' }); });
        expect(await screen.findByText('Deleting 3000 photos… 40%')).toBeTruthy();
        expect(screen.getByRole('progressbar').getAttribute('aria-valuenow')).toBe('40');
    });

    it('shows the result when the job ends, and a person can dismiss it', async () => {
        api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active') ? { jobs: [] } : { jobs: [view({ status: 'done', activeText: '', percent: 100 })] }));
        render(<JobDock />);
        await act(async () => { trackJob('j1', { label: 'Deleting…' }); });
        expect(await screen.findByText('Photos moved to trash')).toBeTruthy();
        expect(screen.getByText('3000 photos moved to Recently Deleted.')).toBeTruthy();
        await act(async () => { screen.getByLabelText('Dismiss').click(); });
        expect(screen.queryByText('Photos moved to trash')).toBeNull();
    });

    it('marks a partial job as a problem', async () => {
        api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active') ? { jobs: [] } : { jobs: [view({ status: 'partial', title: 'Photos moved to trash with errors', message: '2988 photos moved. 12 failed.', activeText: '' })] }));
        const { container } = render(<JobDock />);
        await act(async () => { trackJob('j1', { label: 'Deleting…' }); });
        expect(await screen.findByText('2988 photos moved. 12 failed.')).toBeTruthy();
        expect(container.querySelector('.up-ico.bad')).toBeTruthy();
    });

    it('says what a queued job waits for, under the name of its work', async () => {
        const queued = view({ status: 'queued', activeText: 'Queued. Waiting for other work.', waitingText: 'Waiting for 2 earlier tasks. Now: restoring 25 photos.', percent: null });
        api.get.mockImplementation(async (url: string) => (url.startsWith('/api/jobs/active') ? { jobs: [] } : { jobs: [queued] }));
        render(<JobDock />);
        await act(async () => { trackJob('j1', { label: 'Permanently deleting 24 photos…' }); });
        expect(await screen.findByText('Permanently deleting 24 photos…')).toBeTruthy();
        expect(screen.getByText('Waiting for 2 earlier tasks. Now: restoring 25 photos.')).toBeTruthy();
    });
});
