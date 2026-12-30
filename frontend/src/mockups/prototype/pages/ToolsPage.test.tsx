import React from 'react';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
    toast: vi.fn(), navigate: vi.fn(), confirm: vi.fn(), getTools: vi.fn(), postTools: vi.fn(), postAdmin: vi.fn(), get: vi.fn(),
    route: { page: 'tools', params: {} as Record<string, string> },
}));
vi.mock('../store', () => ({
    useStore: () => ({ toast: mocks.toast, route: mocks.route, navigate: mocks.navigate, totalPhotos: 9000, libraryName: 'Verma family' }),
}));
vi.mock('../../../components/AppServicesProvider', () => ({
    useAppServices: () => ({
        activeJobs: [], clusteringActive: false, clusteringStatusLabel: '', ipworkActive: true, ipworkStatusLabel: 'Running · 214 left',
    }),
}));
vi.mock('../../../services/apiClient', () => ({ get: mocks.get, getTools: mocks.getTools, postTools: mocks.postTools, postAdmin: mocks.postAdmin }));
vi.mock('../../../components/shared/dialogs', () => ({ confirmDialog: mocks.confirm }));
vi.mock('../components/WorkbenchGrid', () => ({
    default: ({ selection, onToggleSelect }: { selection: string[]; onToggleSelect: (id: string) => void }) => (
        <button type="button" onClick={() => onToggleSelect('a.jpg')}>photo a ({selection.length})</button>
    ),
}));
vi.mock('../components/StuckWavesCard', () => ({ default: () => <button type="button">Check waves</button> }));

import ToolsPage from './ToolsPage';

const setPhone = (phone: boolean) => {
    window.matchMedia = ((query: string) => ({
        matches: phone && query.includes('max-width'), media: query, addEventListener: vi.fn(), removeEventListener: vi.fn(),
    })) as unknown as typeof window.matchMedia;
};

const indexes = { indexes: { sort: { ready: true, dirty: false }, lexical: { ready: true, dirty: false }, albums: { ready: true, dirty: true }, people: { ready: false, dirty: false } } };

beforeEach(() => {
    Object.values(mocks).forEach((m) => { if (typeof m === 'function') m.mockReset(); });
    mocks.route.params = {};
    mocks.getTools.mockImplementation(async (path: string) => (path.includes('indexes/status') ? indexes : { actions: [] }));
    mocks.postTools.mockResolvedValue({});
    mocks.confirm.mockResolvedValue(true);
    setPhone(false);
});
afterEach(cleanup);

describe('Tools on a desktop', () => {
    it('shows the five jobs as tabs and opens on Health', async () => {
        render(<ToolsPage />);
        const tabs = screen.getAllByRole('tab').map((t) => t.textContent);
        expect(tabs).toEqual(['Health', 'Workbench', 'Repair', 'History', 'Diagnostics']);
        expect(screen.getByRole('tab', { name: 'Health' }).getAttribute('aria-selected')).toBe('true');
        expect(await screen.findByText('Out of date')).toBeTruthy();
        expect(screen.getByText('Not built')).toBeTruthy();
    });

    it('offers Rebuild only on lists that need it', async () => {
        render(<ToolsPage />);
        await screen.findByText('Out of date');
        const row = (title: string) => screen.getByText(title).closest('.tl-row') as HTMLElement;
        expect(within(row('Albums')).getByRole('button', { name: 'Rebuild' })).toBeTruthy();
        expect(within(row('People')).getByRole('button', { name: 'Rebuild' })).toBeTruthy();
        expect(within(row('Search')).queryByRole('button')).toBeNull();
        fireEvent.click(within(row('Albums')).getByRole('button', { name: 'Rebuild' }));
        await act(async () => {});
        expect(mocks.postTools).toHaveBeenCalledWith('/api/tools/indexes/rebuild/albums', {});
    });

    it('re-runs chosen steps on selected photos on the server', async () => {
        mocks.postAdmin.mockResolvedValue({ queued: 1, failed: 0 });
        render(<ToolsPage />);
        fireEvent.click(screen.getByRole('tab', { name: 'Workbench' }));
        const run = screen.getByRole('button', { name: /Re-run 2 steps on 0 photos/ }) as HTMLButtonElement;
        expect(run.disabled).toBe(true);
        fireEvent.click(screen.getByText(/photo a/));
        const ready = screen.getByRole('button', { name: 'Re-run 2 steps on 1 photo' }) as HTMLButtonElement;
        expect(ready.disabled).toBe(false);
        await act(async () => { fireEvent.click(ready); });
        expect(mocks.postAdmin).toHaveBeenCalledWith('/api/admin/reprocess/photos', { filenames: ['a.jpg'], steps: ['ocr', 'face'] });
    });

    it('says every step re-ran when the server re-runs a wave-owned library in full', async () => {
        mocks.postAdmin.mockResolvedValue({ queued: 1, failed: 0, waveOwned: true });
        render(<ToolsPage />);
        fireEvent.click(screen.getByRole('tab', { name: 'Workbench' }));
        fireEvent.click(screen.getByText(/photo a/));
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Re-run 2 steps on 1 photo' })); });
        expect(mocks.postTools).toHaveBeenCalledWith('/api/tools/workbench/actions', expect.objectContaining({ action: 'reprocess', outcome: 'success' }));
        expect(mocks.toast).toHaveBeenCalledWith('Sent 1 photo to server processing · all steps', undefined, undefined, 'info');
    });

    it('opens the Workbench for a deep link', () => {
        mocks.route.params = { filenames: 'a.jpg,b.jpg' };
        render(<ToolsPage />);
        expect(screen.getByRole('tab', { name: 'Workbench' }).getAttribute('aria-selected')).toBe('true');
        expect(screen.getByText(/photo a \(2\)/)).toBeTruthy();
    });

    it('asks before a repair, says it cannot be stopped, and repeats the action on the confirm button', async () => {
        mocks.postAdmin.mockResolvedValue({ queued: 10, complete: true });
        render(<ToolsPage />);
        fireEvent.click(screen.getByRole('tab', { name: 'Repair' }));
        const row = screen.getByText('Rebuild the search index').closest('.tl-row') as HTMLElement;
        fireEvent.click(within(row).getByRole('button', { name: 'Rebuild' }));
        await act(async () => {});
        const opts = mocks.confirm.mock.calls[0][0];
        expect(opts.title).toBe('Rebuild the search index?');
        expect(opts.confirmLabel).toBe('Rebuild the search index');
        expect(opts.message).toMatch(/9,000 photos/);
        expect(opts.message).toMatch(/cannot be stopped/);
        expect(opts.danger).toBeFalsy();
        expect(mocks.postAdmin).toHaveBeenCalledWith('/api/admin/vector-index/rebuild', { repair: true, confirm: 'REBUILD_VECTOR_INDEX' });
        expect(mocks.toast).toHaveBeenCalledWith('Search index rebuild queued', undefined, undefined, 'info');
    });

    it('runs nothing when the confirmation is declined, and only Clean-up is danger', async () => {
        mocks.confirm.mockResolvedValue(false);
        render(<ToolsPage />);
        fireEvent.click(screen.getByRole('tab', { name: 'Repair' }));
        fireEvent.click(screen.getByRole('button', { name: 'Delete…' }));
        await act(async () => {});
        expect(mocks.confirm.mock.calls[0][0].danger).toBe(true);
        expect(mocks.postAdmin).not.toHaveBeenCalled();
        expect(document.querySelectorAll('.btn-danger')).toHaveLength(1);
    });

    it('dims every other repair while one runs and shows its progress', async () => {
        let release: (v: unknown) => void = () => {};
        mocks.postAdmin.mockReturnValue(new Promise((resolve) => { release = resolve; }));
        render(<ToolsPage />);
        fireEvent.click(screen.getByRole('tab', { name: 'Repair' }));
        const row = screen.getByText('Rebuild the people index').closest('.tl-row') as HTMLElement;
        fireEvent.click(within(row).getByRole('button', { name: 'Rebuild' }));
        await act(async () => {});
        // Once in the row and once in the activity card the widget stack shows.
        expect(screen.getAllByText('Starting…')).toHaveLength(2);
        expect(row.className).toContain('busy');
        const others = screen.getAllByRole('button', { name: /^(Run|Attach|Repair|Delete…|Rebuild)$/ }) as HTMLButtonElement[];
        expect(others.length).toBeGreaterThan(5);
        expect(others.every((b) => b.disabled)).toBe(true);
        await act(async () => { release({ queued: true }); });
        expect(mocks.toast).toHaveBeenCalledWith('People index rebuild queued', undefined, undefined, 'info');
        expect(screen.getAllByRole('button', { name: 'Run' })[0]).toHaveProperty('disabled', false);
    });

    it('records each repair in History under its plain name', async () => {
        mocks.postAdmin.mockResolvedValue({ queued: true });
        render(<ToolsPage />);
        fireEvent.click(screen.getByRole('tab', { name: 'Repair' }));
        const row = screen.getByText('Remove duplicate faces').closest('.tl-row') as HTMLElement;
        fireEvent.click(within(row).getByRole('button', { name: 'Run' }));
        await act(async () => {});
        expect(mocks.postTools).toHaveBeenCalledWith('/api/tools/workbench/actions', expect.objectContaining({ action: 'Remove duplicate faces', outcome: 'success' }));
    });
});

describe('Tools on a phone', () => {
    beforeEach(() => setPhone(true));

    it('opens to a list of the five jobs with no tab row, and each opens as its own page with a back button', async () => {
        render(<ToolsPage />);
        expect(screen.queryByRole('tab')).toBeNull();
        const list = screen.getByRole('list');
        expect(within(list).getAllByRole('listitem').map((i) => i.querySelector('b')?.textContent)).toEqual(['Health', 'Workbench', 'Repair', 'History', 'Diagnostics']);
        expect(await within(list).findByText(/1 list out of date|2 lists out of date/)).toBeTruthy();
        fireEvent.click(screen.getByText('Diagnostics'));
        expect(screen.getByRole('heading', { name: 'Diagnostics' })).toBeTruthy();
        fireEvent.click(screen.getByRole('button', { name: /Tools/ }));
        expect(screen.getByRole('heading', { name: 'Tools' })).toBeTruthy();
        expect(screen.getByRole('list')).toBeTruthy();
    });

    it('confirms a repair in a bottom sheet whose primary button repeats the action', async () => {
        mocks.postAdmin.mockResolvedValue({ queued: 1, complete: true, skipped: 0, failed: 0 });
        render(<ToolsPage />);
        fireEvent.click(screen.getByText('Repair'));
        fireEvent.click(screen.getByText('Re-run everything').closest('button')!);
        expect(mocks.confirm).not.toHaveBeenCalled();
        const sheet = await screen.findByText(/This checks every photo again/);
        expect(sheet.textContent).toMatch(/roughly 2 hours/);
        expect(sheet.textContent).toMatch(/cannot be stopped/);
        expect(mocks.postAdmin).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: 'Re-run everything' }));
        await act(async () => {});
        expect(mocks.postAdmin).toHaveBeenCalledWith('/api/admin/backfill/photos', expect.objectContaining({ repair: true }));
    });

    it('closes the sheet without running when cancelled', async () => {
        render(<ToolsPage />);
        fireEvent.click(screen.getByText('Repair'));
        fireEvent.click(screen.getByText('Delete leftover data').closest('button')!);
        await screen.findByText(/This removes rows and files/);
        fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
        expect(screen.queryByText(/This removes rows and files/)).toBeNull();
        expect(mocks.postAdmin).not.toHaveBeenCalled();
    });
});
