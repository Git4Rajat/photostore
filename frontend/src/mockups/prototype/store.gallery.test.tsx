import React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
    get: vi.fn(), post: vi.fn(), index: vi.fn(), token: vi.fn(),
    albumsIndex: vi.fn(),
    labelPerson: vi.fn(), poll: vi.fn(), track: vi.fn(), failed: vi.fn(), postTools: vi.fn(), findFaces: vi.fn(),
}));
vi.mock('../../services/apiClient', () => ({ get: mocks.get, post: mocks.post, postTools: mocks.postTools }));
vi.mock('../../services/localSortIndex', () => ({
    getLocalSortIndex: mocks.index, invalidateLocalSortIndex: vi.fn(), isServerPagedLibrary: () => false,
    patchLocalSortIndexRow: vi.fn(), removeLocalSortIndexRows: vi.fn(), clearLocalSortIndexRemovals: vi.fn(),
}));
vi.mock('../../services/mediaToken', () => ({
    getMediaToken: mocks.token, getCachedMediaToken: () => null,
    thumbnailUrlForBlob: (blob: string, token: unknown) => token ? `https://storage.invalid/${blob}` : '',
}));
vi.mock('../../services/backgroundRequestQueue', () => ({ enqueueBackgroundRequest: (task: () => Promise<unknown>) => task() }));
vi.mock('../../services/indexBuilding', () => ({ reportIndexBuilding: vi.fn(), onIndexReady: () => () => {} }));
vi.mock('../../services/faceService', async (importOriginal) => {
    const actual = await importOriginal<typeof import('../../services/faceService')>();
    return { ...actual, default: { ...actual.default, labelPerson: mocks.labelPerson, findPersonFaces: mocks.findFaces } };
});
vi.mock('../../services/libraryClient', () => ({}));
vi.mock('../../services/thumbnailAccessCache', () => ({ resolveThumbnailAccessUrls: vi.fn() }));
vi.mock('../../services/localAlbumsIndex', () => ({ getLocalAlbumsIndex: mocks.albumsIndex, invalidateLocalAlbumsIndex: vi.fn() }));
vi.mock('../../services/localPeopleIndex', () => ({ invalidateLocalPeopleIndex: vi.fn() }));
vi.mock('../../services/jobNotifications', () => ({ requestJobPoll: mocks.poll }));
vi.mock('../../services/jobTracker', () => ({ trackJob: mocks.track, fetchFailedItems: mocks.failed }));

import { __resetPendingEditsForTests, beginPendingEdit, confirmPendingEdit, rollbackPendingEdit, pendingEditScope } from '../../services/pendingEdits';
import { AlbumsPage } from './pages/AlbumsPage';
import CommandBar from './components/CommandBar';
import { __resetAlbumOperationsForTests, beginAlbumDelete, updateAlbumCreateReceipt, hasAlbumDeleteTombstone, clearAlbumDeleteTombstone } from '../../services/albumOperations';
import { clearLocalSortIndexRemovals } from '../../services/localSortIndex';
import { galleryIndexPhoto, StoreProvider, useStore } from './store';

let store: ReturnType<typeof useStore>;
function Probe() {
    store = useStore();
    return null;
}
const rows = () => Array.from({ length: 800 }, (_, i) => ({
    filename: `p${i}.jpg`, captureDate: '2026-01-01T00:00:00Z', uploadDate: null,
    rating: 3, likes: 1, thumb: `blob-${i}`,
    gallery: { liked: true, rotation: 90, thumbnailRotation: 0, personIds: ['p1'], tags: ['beach'], processing: { thumbnail: 'done' } },
}));

describe('index-backed gallery', () => {
    beforeEach(() => {
        __resetPendingEditsForTests();
        __resetAlbumOperationsForTests();
        mocks.get.mockReset().mockResolvedValue({ years: {} });
        mocks.post.mockReset().mockImplementation(async (path: string, data: {filenames?: string[]}) => (
            path === '/photos/rate-multiple' ? {rated: data.filenames || []} : {photos: []}
        ));
        mocks.index.mockReset().mockResolvedValue(rows());
        mocks.token.mockReset().mockResolvedValue({ baseUrl: 'https://storage.invalid', sas: 'token' });
        mocks.albumsIndex.mockReset().mockResolvedValue([]);
        mocks.labelPerson.mockReset().mockResolvedValue({ success: true });
        mocks.poll.mockReset();
        mocks.track.mockReset();
        mocks.failed.mockReset().mockResolvedValue([]);
        mocks.postTools.mockReset().mockRejectedValue(new Error('Source unavailable'));
    });
    afterEach(() => { cleanup(); vi.restoreAllMocks(); });

    it('removing photos from an album calls the album route, updates its count, and does not delete them', async () => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Trip', photoCount: 3, coverFilename: ''}]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums.find((a) => a.id === 'a1')?.photoCount).toBe(3);
        act(() => { store.setSelectMode(true); store.selectMany(['p1.jpg', 'p2.jpg']); });
        await act(async () => { store.removePhotosFromAlbum('a1', ['p1.jpg', 'p2.jpg']); });
        expect(mocks.post).toHaveBeenCalledWith('/albums/a1/photos/remove', { filenames: ['p1.jpg', 'p2.jpg'] });
        expect(mocks.post).not.toHaveBeenCalledWith('/photos/delete', expect.anything());
        expect(store.albums.find((a) => a.id === 'a1')?.photoCount).toBe(1);
        expect(store.selectMode).toBe(false);
        expect(store.selection).toEqual([]);
    });

    it.each([
        ['done', { status: 'done', failedItems: 0 }, 'Deleted 2 items', false],
        ['failed', { status: 'failed', failedItems: 0 }, 'Couldn’t delete photos', true],
        ['partial', { status: 'partial', failedItems: 1 }, 'Deleted 1 of 2 items; 1 couldn’t be deleted', false],
    ])('a queued delete is followed by the job tracker and reports its end (%s)', async (_case, view, message, rolledBack) => {
        mocks.post.mockImplementation(async (path: string) => (path === '/photos/delete' ? { status: 'queued', jobId: 'job-1' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.deletePhotos(['p1.jpg', 'p2.jpg']); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledTimes(1));
        expect(mocks.track).toHaveBeenCalledWith('job-1', expect.objectContaining({ label: 'Deleting 2 items…' }));
        expect(mocks.poll).not.toHaveBeenCalled();
        act(() => { mocks.track.mock.calls[0][1].onSettled(view); });
        const messages = store.toasts.map((t) => t.message);
        if (rolledBack) expect(store.photos.some((p) => p.id === 'p1.jpg')).toBe(true);
        if (_case === 'failed') expect(messages).not.toContain('Deleted 2 items');
        else expect(messages).toContain(message);
    });

    it('a partly failed queued delete puts back only the photos the server named', async () => {
        mocks.post.mockImplementation(async (path: string) => (path === '/photos/delete' ? { status: 'queued', jobId: 'job-1' } : { photos: [] }));
        mocks.failed.mockResolvedValue(['p2.jpg']);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.deletePhotos(['p1.jpg', 'p2.jpg']); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledTimes(1));
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-1', status: 'partial', failedItems: 1, hasFailedList: true }); });
        expect(mocks.failed).toHaveBeenCalledWith('job-1');
        // p2 leaves the trash again; p1 stays there.
        await waitFor(() => expect(store.trash.map((t) => t.photo.id)).toEqual(['p1.jpg']));
    });

    it.each([
        ['done', { status: 'done', failedItems: 0 }, 'Restored 2 items'],
        ['failed', { status: 'failed', failedItems: 0 }, 'Couldn’t restore 2 items'],
        ['partial', { status: 'partial', failedItems: 1 }, 'Restored 1 of 2 items; 1 couldn’t be restored'],
    ])('a queued restore is followed by the job tracker and reports its end (%s)', async (_case, view, message) => {
        mocks.post.mockImplementation(async (path: string) => (path === '/photos/trash/restore' ? { status: 'queued', jobId: 'job-2' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.restorePhotos(['p1.jpg', 'p2.jpg']); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledTimes(1));
        expect(mocks.track).toHaveBeenCalledWith('job-2', expect.objectContaining({ label: 'Restoring 2 items…' }));
        expect(store.toasts.map((t) => t.message)).not.toContain('Restored 2 items');
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-2', ...view }); });
        expect(store.toasts.map((t) => t.message)).toContain(message);
    });

    it('a queued restore of everything is followed by the job tracker', async () => {
        mocks.post.mockImplementation(async (path: string) => (path === '/photos/trash/restore-all' ? { status: 'queued', jobId: 'job-3' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.restoreAllTrash(); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledWith('job-3', expect.objectContaining({ label: 'Restoring everything from Recently Deleted…' })));
        expect(store.toasts.map((t) => t.message)).not.toContain('Restored everything from Recently Deleted');
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-3', status: 'done' }); });
        expect(store.toasts.map((t) => t.message)).toContain('Restored everything from Recently Deleted');
    });

    it('a queued smart album ends its call when the job ends, with the new album id', async () => {
        mocks.post.mockImplementation(async (path: string) => (path === '/albums/autocreate' ? { status: 'queued', jobId: 'job-4' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        let result: { albumId: string; count: number } | undefined;
        await act(async () => { void store.autoCreateAlbum('location').then((r) => { result = r; }); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledWith('job-4', expect.objectContaining({ label: 'Creating a smart album…' })));
        expect(result).toBeUndefined();
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-4', status: 'done', albumId: 'al9', totalItems: 0 }); });
        await waitFor(() => expect(result).toEqual({ albumId: 'al9', count: 1 }));
    });

    it('a queued smart album that fails returns no album and reports it', async () => {
        mocks.post.mockImplementation(async (path: string) => (path === '/albums/autocreate' ? { status: 'queued', jobId: 'job-5' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        let result: { albumId: string } | undefined;
        await act(async () => { void store.autoCreateAlbum('location').then((r) => { result = r; }); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledTimes(1));
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-5', status: 'failed' }); });
        await waitFor(() => expect(result?.albumId).toBe(''));
        expect(store.toasts.map((t) => t.message)).toContain('Couldn’t create smart album');
    });

    it.each([
        ['done', { status: 'done', failedItems: 0 }, 'Added 2 to “Trip”'],
        ['failed', { status: 'failed', failedItems: 0 }, 'Couldn’t add 2 photos to “Trip”'],
        ['partial', { status: 'partial', failedItems: 1 }, 'Added 1 of 2 to “Trip”; 1 couldn’t be added'],
    ])('a queued add to an album is followed by the job tracker (%s)', async (_case, view, message) => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Trip', photoCount: 3, coverFilename: ''}]);
        mocks.post.mockImplementation(async (path: string) => (path === '/albums/a1/photos/add' ? { status: 'queued', jobId: 'job-6' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        let ended = false;
        await act(async () => { void store.addPhotosToAlbum('a1', ['p1.jpg', 'p2.jpg']).then(() => { ended = true; }); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledWith('job-6', expect.objectContaining({ label: 'Adding 2 to “Trip”…' })));
        expect(ended).toBe(false);
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-6', ...view }); });
        await waitFor(() => expect(ended).toBe(true));
        expect(store.toasts.map((t) => t.message)).toContain(message);
    });

    it.each([
        ['done', { status: 'done', failedItems: 0 }, 'Deleted 0 people'],
        ['failed', { status: 'failed', failedItems: 0 }, 'Couldn’t delete people'],
        ['partial', { status: 'partial', failedItems: 1 }, 'Deleted 1 of 2; 1 couldn’t be deleted'],
    ])('a queued people delete is followed by the job tracker (%s)', async (_case, view, message) => {
        mocks.post.mockImplementation(async (path: string) => (path === '/api/persons/delete' ? { status: 'queued', jobId: 'job-7' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.deletePeopleBatch(['pa', 'pb']); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledWith('job-7', expect.objectContaining({ label: 'Deleting 0 people…' })));
        expect(store.toasts.map((t) => t.message)).not.toContain('Deleted 0 people');
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-7', ...view }); });
        expect(store.toasts.map((t) => t.message)).toContain(message);
    });

    it.each([
        ['done', { status: 'done', failedItems: 0 }, 'Merged 2 pairs'],
        ['failed', { status: 'failed', failedItems: 0 }, 'Couldn’t merge 2 suggested pairs'],
        ['partial', { status: 'partial', failedItems: 1, hasFailedList: true }, 'Merged 1 of 2; 1 couldn’t be merged'],
    ])('a queued merge batch is followed by the job tracker (%s)', async (_case, view, message) => {
        mocks.post.mockImplementation(async (path: string) => (path === '/api/persons/merge/batch' ? { status: 'queued', jobId: 'job-8' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        const pairs = [{ targetPersonId: 'pa', mergeIds: ['pb'] }, { targetPersonId: 'pc', mergeIds: ['pd'] }];
        await act(async () => { store.mergeSuggestionsBatch(pairs); });
        expect(mocks.post).toHaveBeenCalledWith('/api/persons/merge/batch', { merges: pairs });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledWith('job-8', expect.objectContaining({ label: 'Merging 2 pairs…' })));
        expect(store.toasts.map((t) => t.message)).not.toContain('Merged 2 pairs');
        mocks.failed.mockResolvedValue(['pc']);
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-8', ...view }); });
        expect(store.toasts.map((t) => t.message)).toContain(message);
        if (view.status === 'partial') expect(mocks.failed).toHaveBeenCalledWith('job-8');
    });

    it('a merge batch that runs in the request reports the pairs that failed', async () => {
        mocks.post.mockImplementation(async (path: string) => (path === '/api/persons/merge/batch'
            ? { success: false, results: [{ targetPersonId: 'pa', success: true }, { targetPersonId: 'pc', success: false, error: 'x' }] }
            : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.mergeSuggestionsBatch([{ targetPersonId: 'pa', mergeIds: ['pb'] }, { targetPersonId: 'pc', mergeIds: ['pd'] }]); });
        await waitFor(() => expect(store.toasts.map((t) => t.message)).toContain('Merged 1 of 2; 1 couldn’t be merged'));
        expect(mocks.track).not.toHaveBeenCalled();
    });

    it.each([
        ['done', { status: 'done', failedItems: 0 }, 'Removed 2 faces'],
        ['failed', { status: 'failed', failedItems: 0 }, 'Couldn’t remove 2 faces'],
        ['partial', { status: 'partial', failedItems: 1 }, 'Removed 1 of 2; 1 couldn’t be removed'],
    ])('a queued face removal is followed by the job tracker (%s)', async (_case, view, message) => {
        mocks.post.mockImplementation(async (path: string) => (path === '/api/faces/delete' ? { status: 'queued', jobId: 'job-10' } : { photos: [] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.removeFacesBatch(['f1', 'f2']); });
        await waitFor(() => expect(mocks.track).toHaveBeenCalledWith('job-10', expect.objectContaining({ label: 'Removing 2 faces…' })));
        expect(store.toasts.map((t) => t.message)).not.toContain('Removed 2 faces');
        await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-10', ...view }); });
        expect(store.toasts.map((t) => t.message)).toContain(message);
    });

    it('deleting a selection ends select mode and the toast offers no Undo', async () => {
        mocks.post.mockImplementation(async (path: string, data: {filenames?: string[]}) => (
            path === '/photos/delete' ? { deleted: data.filenames || [] } : { photos: [] }
        ));
        render(<StoreProvider><Probe /></StoreProvider>);
        act(() => { store.setSelectMode(true); store.selectMany(['p1.jpg', 'p2.jpg']); });
        await act(async () => { store.deletePhotos(['p1.jpg', 'p2.jpg']); });
        expect(mocks.post).toHaveBeenCalledWith('/photos/delete', { filenames: ['p1.jpg', 'p2.jpg'] });
        expect(store.selectMode).toBe(false);
        expect(store.selection).toEqual([]);
        await waitFor(() => expect(store.toasts.map((t) => t.message)).toContain('Deleted 2 items'));
        expect(store.toasts.find((t) => t.message === 'Deleted 2 items')?.actionLabel).toBeUndefined();
    });

    it.each([
        ['queued on the worker', () => Promise.resolve({ success: true, queued: true, propagateJobId: 'job-9' }), 'Looking for more faces. You’ll get a notification when it’s done.', true],
        ['run inline', () => Promise.resolve({ success: true, queued: false, autoAssignedFaces: 3 }), 'Added 3 matching faces', false],
        ['too few faces', () => Promise.resolve({ success: true, queued: false, skipped: 'not enough anchor faces' }), 'This person needs at least 2 faces before more can be found', false],
        ['failed', () => Promise.reject(new Error('offline')), 'Couldn’t look for more faces', false],
    ])('find more faces asks the server to search (%s)', async (_case, reply, message, polls) => {
        mocks.findFaces.mockReset().mockImplementation(reply);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.findMoreFaces('p1'); });
        expect(mocks.findFaces).toHaveBeenCalledWith('p1');
        expect(store.toasts.map((t) => t.message)).toContain(message);
        expect(mocks.track).toHaveBeenCalledTimes(polls ? 1 : 0);
        if (polls) expect(mocks.track).toHaveBeenCalledWith('job-9', expect.objectContaining({ notify: true }));
    });

    it('Show in Gallery loads the page holding a far-down photo and opens the viewer on the gallery sequence', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photos.some((p) => p.id === 'p700.jpg')).toBe(false);
        await act(async () => { await store.focusPhoto('p700.jpg'); });
        await waitFor(() => expect(store.viewer).not.toBeNull());
        expect(store.photos.some((p) => p.id === 'p700.jpg')).toBe(true);
        expect(store.viewer?.ids[store.viewer.index]).toBe('p700.jpg');
        expect(store.viewer?.ids.length).toBeGreaterThan(1);
        expect(store.viewer?.extendable).toBe(true);
    });

    it('Show in Gallery clears filters that would hide the photo', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        act(() => store.setGalleryRating(5));
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photos).toHaveLength(0);
        await act(async () => { await store.focusPhoto('p5.jpg'); });
        await waitFor(() => expect(store.viewer).not.toBeNull());
        expect(store.galleryFilters.rating).toBe(0);
        expect(store.viewer?.ids[store.viewer.index]).toBe('p5.jpg');
        expect(store.viewer?.ids.length).toBeGreaterThan(1);
    });

    it('Back closes the open viewer and leaves the page under it alone', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { store.navigate('albums', { albumId: 'a1' }); });
        const before = store.route;
        act(() => { store.openViewer(['p1.jpg', 'p2.jpg'], 1); });
        expect(window.history.state).toEqual({ keepsakeViewer: true });
        await act(async () => {
            window.history.back();
            await new Promise((resolve) => window.addEventListener('popstate', resolve, { once: true }));
        });
        expect(store.viewer).toBeNull();
        expect(store.route).toBe(before);
        expect(window.location.search).toContain('albumId=a1');
    });

    it('closing the viewer from its own Back button drops its history entry', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { store.navigate('albums', { albumId: 'a2' }); });
        act(() => { store.openViewer(['p1.jpg'], 0); });
        const popped = new Promise((resolve) => window.addEventListener('popstate', resolve, { once: true }));
        // The history step happens in an effect after the close renders, so
        // wait for it outside act (inside, act would hold the effect back).
        act(() => { store.closeViewer(); });
        await act(async () => { await popped; });
        expect(window.history.state).toBeNull();
        expect(store.route.params.albumId).toBe('a2');
    });

    it('rating a selection from the selection bar ends select mode', async () => {
        render(<StoreProvider><Probe /><CommandBar /></StoreProvider>);
        act(() => { store.setSelectMode(true); store.selectMany(['p1.jpg', 'p2.jpg']); });
        fireEvent.click(screen.getByRole('button', { name: 'Rate' }));
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: '4 stars' })); });
        expect(mocks.post).toHaveBeenCalledWith('/photos/rate-multiple', { filenames: ['p1.jpg', 'p2.jpg'], rating: 4 });
        expect(store.selectMode).toBe(false);
        expect(screen.queryByRole('toolbar', { name: 'Selection actions' })).toBeNull();
    });

    it('restoring all of the trash un-hides the photos the server restored, even ones this tab never loaded', async () => {
        mocks.post.mockResolvedValue({ restored: ['gone.jpg'], success: true });
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { store.restoreAllTrash(); });
        expect(mocks.post).toHaveBeenCalledWith('/photos/trash/restore-all', {});
        await waitFor(() => expect(clearLocalSortIndexRemovals).toHaveBeenCalledWith(['gone.jpg']));
    });

    it('audit: purging an album deleted in another browser must create local protection', async () => {
        mocks.get.mockResolvedValue({albums:[{id:'a1',name:'Old',photoCount:1,deleted:true}]});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.reloadAlbumTrash();});
        expect(store.albumTrash.length).toBe(1);
        await act(async()=>{store.purgeAlbum('a1');});
        mocks.albumsIndex.mockResolvedValue([{albumId:'a1',name:'Old',photoCount:1,coverFilename:''}]);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums).toEqual([]);
    });
    it('audit: a legacy fallback cannot retire protection against a stale index', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        mocks.get.mockResolvedValue({albums:[{id:'a1',name:'Birthday',photoCount:0}]});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        mocks.albumsIndex.mockRejectedValueOnce(new Error('index unavailable'));
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.some(a=>a.id==='a1')).toBe(true);
        mocks.albumsIndex.mockResolvedValue([]);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.some(a=>a.id==='a1')).toBe(true);
    });
    it('audit: a failed explicit album read presents retry instead of endless resolving', async () => {
        mocks.get.mockImplementation(async (url:string) => {
            if(url.startsWith('/albums/a1')) throw {status:503};
            return {years:{}};
        });
        render(<StoreProvider><Probe /><AlbumsPage /></StoreProvider>);
        await act(async()=>{store.navigate('albums',{albumId:'a1'});});
        await waitFor(()=>expect(mocks.get.mock.calls.some(([url])=>String(url).startsWith('/albums/a1'))).toBe(true));
        await waitFor(()=>expect(store.isAlbumPhotosLoading('a1')).toBe(false));
        expect(screen.getByText('Opening album…')).toBeTruthy();
        expect(screen.queryByRole('button',{name:/retry/i})).not.toBeNull();
    });
    it('audit: purged albums remain hidden from older index snapshots', async () => {
        mocks.albumsIndex.mockResolvedValue([{albumId:'a1',name:'Old',photoCount:1,coverFilename:''}]);
        beginAlbumDelete('a1');
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums).toEqual([]);
        await act(async()=>{store.purgeAlbum('a1');});
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums).toEqual([]);
    });
    it('audit: a pending created album retains its saved membership count', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        mocks.get.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:2},photos:[]});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        await act(async()=>{store.addPhotosToAlbum('a1',['p0.jpg','p1.jpg']);});
        expect(store.albums.find(a=>a.id==='a1')?.photoCount).toBe(2);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.find(a=>a.id==='a1')?.photoCount).toBe(2);
    });

    it('addPhotosToAlbum resolves only after the server request settles, so chunked adds can run one at a time', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        mocks.get.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:1},photos:[]});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        let release: (v: unknown) => void = () => {};
        mocks.post.mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }));
        let settled = false;
        await act(async()=>{void store.addPhotosToAlbum('a1',['p0.jpg']).then(()=>{settled=true;});});
        expect(settled).toBe(false);
        await act(async()=>{release({album:{id:'a1',name:'Birthday',photoCount:1}});});
        expect(settled).toBe(true);
    });

    it('audit: confirming one index presence cannot let a later old index erase the album', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        mocks.albumsIndex.mockResolvedValue([{albumId:'a1',name:'Birthday',photoCount:0,coverFilename:''}]);
        await act(async()=>{await store.fetchAlbums(true);});
        mocks.albumsIndex.mockResolvedValue([]);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.some(a=>a.id==='a1')).toBe(true);
    });
    it('audit: a failed delete must preserve the pending create receipt', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        mocks.post.mockRejectedValue(new Error('offline'));
        await act(async()=>{store.deleteAlbum('a1');});
        expect(store.albums.some(a=>a.id==='a1')).toBe(true);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.some(a=>a.id==='a1')).toBe(true);
    });
    it('audit: confirmed add count persists even if detail refresh fails', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        mocks.post.mockResolvedValue({success:true,added:['p0.jpg','p1.jpg'],album:{id:'a1',name:'Birthday',photoCount:2}});
        mocks.get.mockImplementation(async (url:string)=>{if(url.startsWith('/albums/a1')) throw {status:503}; return {years:{}};});
        await act(async()=>{store.addPhotosToAlbum('a1',['p0.jpg','p1.jpg']);});
        expect(store.albums.find(a=>a.id==='a1')?.photoCount).toBe(2);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.find(a=>a.id==='a1')?.photoCount).toBe(2);
    });

    it('audit: a confirmed missing source album must not be re-injected forever', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        mocks.get.mockImplementation(async (url:string)=>{if(url.startsWith('/albums/a1')) throw {status:404}; return {years:{}};});
        await act(async()=>{await store.openAlbum('a1');});
        expect(store.isAlbumMissing('a1')).toBe(true);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.some(a=>a.id==='a1')).toBe(false);
    });
    it('audit: a stale present index row cannot revert a confirmed membership count', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        mocks.post.mockResolvedValue({success:true,added:['p0.jpg','p1.jpg'],album:{id:'a1',name:'Birthday',photoCount:2}});
        mocks.get.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:2},photos:[]});
        await act(async()=>{store.addPhotosToAlbum('a1',['p0.jpg','p1.jpg']);});
        expect(store.albums.find(a=>a.id==='a1')?.photoCount).toBe(2);
        mocks.albumsIndex.mockResolvedValue([{albumId:'a1',name:'Birthday',photoCount:0,coverFilename:''}]);
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.find(a=>a.id==='a1')?.photoCount).toBe(2);
    });
    it('audit: a stale missing index row must not undo the newly created album name', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        await act(async()=>{store.renameAlbum('a1','New name');});
        expect(store.albums.find(a=>a.id==='a1')?.name).toBe('New name');
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.find(a=>a.id==='a1')?.name).toBe('New name');
    });

// StoreProvider reproduction; insert inside store.gallery.test.tsx describe block.
    it('audit: a current source read must supersede an older create draft', async () => {
        mocks.post.mockResolvedValue({album:{id:'a1',name:'Birthday',photoCount:0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async()=>{await store.createAlbum('Birthday');});
        // Another client has subsequently renamed it and added photos.
        mocks.albumsIndex.mockRejectedValueOnce(new Error('index unavailable'));
        mocks.get.mockResolvedValue({albums:[{id:'a1',name:'Remote name',photoCount:5}]});
        await act(async()=>{await store.fetchAlbums(true);});
        expect(store.albums.find(a=>a.id==='a1')).toMatchObject({name:'Remote name',photoCount:5});
    });

    it('keeps an album visible after a retryable detail failure and recovers on retry', async () => {
        mocks.post.mockResolvedValue({album: {id: 'a1', name: 'Birthday', photoCount: 0}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.createAlbum('Birthday'); });
        mocks.get.mockRejectedValue({status: 503});
        await act(async () => { await store.openAlbum('a1'); });
        expect(store.isAlbumMissing('a1')).toBe(false);
        expect(store.isAlbumOpenFailed('a1')).toBe(true);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums.find(a => a.id === 'a1')).toBeDefined();
        mocks.get.mockResolvedValue({album: {id: 'a1', name: 'Birthday', photoCount: 5}, photos: []});
        await act(async () => { await store.openAlbum('a1'); });
        expect(store.isAlbumOpenFailed('a1')).toBe(false);
        expect(store.albums.find(a => a.id === 'a1')?.photoCount).toBe(5);
    });

    it('advances the creation draft from a newer index without losing older-index protection', async () => {
        mocks.post.mockResolvedValue({album: {id: 'a1', name: 'Birthday', photoCount: 0, updatedAt: '2026-10-22T10:00:00+00:00'}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.createAlbum('Birthday'); });
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Remote', photoCount: 5, coverFilename: '', updatedAt: '2026-10-22T10:00:01+00:00'}]);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums.find(a => a.id === 'a1')).toMatchObject({name: 'Remote', photoCount: 5});
        mocks.albumsIndex.mockResolvedValue([]);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums.find(a => a.id === 'a1')).toMatchObject({name: 'Remote', photoCount: 5});
    });

    it.each(['network', 'partial', 'unacknowledged'])('rolls back a failed delete of an unloaded album (%s)', async (failure) => {
        render(<StoreProvider><Probe /></StoreProvider>);
        if (failure === 'network') mocks.post.mockRejectedValue(new Error('offline'));
        else mocks.post.mockResolvedValue(failure === 'partial'
            ? {deletedAlbums: [], albumErrors: [{albumId: 'unloaded', error: 'write failed'}], success: false}
            : {success: false});
        await act(async () => { store.deleteAlbum('unloaded'); });
        expect(hasAlbumDeleteTombstone('unloaded')).toBe(false);
        expect(store.toasts.at(-1)?.message).toBe('Couldn’t delete the album');
        mocks.albumsIndex.mockResolvedValue([{albumId: 'unloaded', name: 'Still exists', photoCount: 1, coverFilename: ''}]);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums.map(album => album.id)).toContain('unloaded');
    });

    it('keeps confirmed unloaded deletes hidden while rolling back failed ids', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        mocks.post.mockResolvedValue({deletedAlbums: ['deleted'], albumErrors: [{albumId: 'failed', error: 'write failed'}], success: false});
        await act(async () => { store.deleteAlbums(['deleted', 'failed']); });
        expect(hasAlbumDeleteTombstone('deleted')).toBe(true);
        expect(hasAlbumDeleteTombstone('failed')).toBe(false);
        expect(store.toasts.at(-1)?.message).toBe('Deleted 1 of 2 albums — 1 failed');
    });

    it('never saves an optimistic name into the creation draft when a legacy read loses its observation token', async () => {
        mocks.post.mockResolvedValue({album: {id: 'a1', name: 'Birthday', photoCount: 0, updatedAt: '2026-10-22T10:00:00+00:00'}});
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.createAlbum('Birthday'); await store.fetchAlbums(true); });
        let finish!: (value: unknown) => void;
        mocks.get.mockImplementation((url: string) => url === '/albums' ? new Promise(resolve => { finish = resolve; }) : Promise.resolve({years: {}}));
        mocks.albumsIndex.mockResolvedValueOnce(null);
        let read!: Promise<void>;
        await act(async () => { read = store.fetchAlbums(true); });
        await waitFor(() => expect(finish).toBeDefined());
        const rename = beginPendingEdit('album', 'a1', {name: 'Unsaved'});
        updateAlbumCreateReceipt('a1', {photoCount: 1, updatedAt: '2026-10-22T10:00:01+00:00'});
        await act(async () => {
            finish({albums: [{id: 'a1', name: 'Remote', photoCount: 5, updatedAt: '2026-10-22T10:00:02+00:00'}]});
            await read;
        });
        expect(store.albums[0].name).toBe('Unsaved');
        rollbackPendingEdit(rename);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums[0]).toMatchObject({name: 'Remote', photoCount: 5});
    });

    it.each([400, 403])('shows a terminal album error without retry or deletion for status %s', async (status) => {
        mocks.get.mockImplementation(async (url: string) => {
            if (url.startsWith('/albums/a1')) throw {status};
            return {years: {}};
        });
        render(<StoreProvider><Probe /><AlbumsPage /></StoreProvider>);
        await act(async () => { store.navigate('albums', {albumId: 'a1'}); });
        await waitFor(() => expect(screen.getByText('This album can’t be opened')).toBeTruthy());
        expect(screen.queryByRole('button', {name: /retry/i})).toBeNull();
        expect(hasAlbumDeleteTombstone('a1')).toBe(false);
    });

    it.each([true, false])('restores a loaded album after overlapping delete failures (older first: %s)', async (olderFirst) => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Still exists', photoCount: 1, coverFilename: ''}]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        const failures: Array<(error: Error) => void> = [];
        mocks.post.mockImplementation(() => new Promise((_resolve, reject) => { failures.push(reject); }));
        await act(async () => { store.deleteAlbum('a1'); });
        await act(async () => { store.deleteAlbum('a1'); });
        await act(async () => { failures[olderFirst ? 0 : 1](new Error('offline')); });
        await act(async () => { failures[olderFirst ? 1 : 0](new Error('offline')); });
        expect(hasAlbumDeleteTombstone('a1')).toBe(false);
        expect(store.albums.map(album => album.id)).toEqual(['a1']);
    });

    it('keeps an already loaded album visible when its photo request is rejected', async () => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Birthday', photoCount: 1, coverFilename: ''}]);
        mocks.get.mockImplementation(async (url: string) => {
            if (url.startsWith('/albums/a1')) throw {status: 403};
            return {years: {}};
        });
        render(<StoreProvider><Probe /><AlbumsPage /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); store.navigate('albums', {albumId: 'a1'}); });
        await waitFor(() => expect(store.isAlbumOpenTerminal('a1')).toBe(true));
        expect(screen.queryByText('This album can’t be opened')).toBeNull();
        expect(screen.getAllByText('Birthday').length).toBeGreaterThan(0);
    });

    it.each([false, true])('does not reuse a snapshot after out-of-band tombstone clearing (next delete overlaps: %s)', async (overlap) => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Old', photoCount: 1, coverFilename: ''}]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        const failures: Array<(error: Error) => void> = [];
        mocks.post.mockImplementation(() => new Promise((_resolve, reject) => { failures.push(reject); }));
        await act(async () => { store.deleteAlbum('a1'); });
        clearAlbumDeleteTombstone('a1'); // restore/storage event supersedes the first attempt
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Restored', photoCount: 5, coverFilename: ''}]);
        await act(async () => { await store.fetchAlbums(true); });
        if (!overlap) await act(async () => { failures[0](new Error('old request failed')); });
        await act(async () => { store.deleteAlbum('a1'); });
        if (overlap) await act(async () => { failures[0](new Error('old request failed')); });
        await act(async () => { failures[1](new Error('new request failed')); });
        expect(store.albums).toHaveLength(1);
        expect(store.albums[0]).toMatchObject({name: 'Restored', photoCount: 5});
        expect(hasAlbumDeleteTombstone('a1')).toBe(false);
    });

    it('does not resurrect an album when a detail GET finishes during delete', async () => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Birthday', photoCount: 1, coverFilename: ''}]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        let finishGet!: (value: unknown) => void;
        mocks.get.mockImplementation((url: string) => url.startsWith('/albums/a1')
            ? new Promise(resolve => { finishGet = resolve; }) : Promise.resolve({years: {}}));
        let finishDelete!: (value: unknown) => void;
        mocks.post.mockImplementation(() => new Promise(resolve => { finishDelete = resolve; }));
        let read!: Promise<void>;
        await act(async () => { read = store.openAlbum('a1'); });
        await act(async () => { store.deleteAlbum('a1'); });
        await act(async () => {
            finishGet({album: {id: 'a1', name: 'Birthday', photoCount: 1}, photos: []});
            await read;
        });
        expect(store.albums).toEqual([]);
        expect(store.isAlbumPhotosLoading('a1')).toBe(false);
        expect(hasAlbumDeleteTombstone('a1')).toBe(true);
        await act(async () => { finishDelete({deletedAlbums: ['a1']}); });
    });

    it('does not open or add photos to an album already covered by a tombstone', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        beginAlbumDelete('a1');
        mocks.get.mockClear(); mocks.post.mockClear();
        await act(async () => { await store.openAlbum('a1'); store.addPhotosToAlbum('a1', ['p0.jpg']); });
        expect(mocks.get.mock.calls.filter(([url]) => String(url).startsWith('/albums/a1'))).toHaveLength(0);
        expect(mocks.post).not.toHaveBeenCalled();
    });

    it('does not reopen an album when a photo-add response arrives during delete', async () => {
        mocks.albumsIndex.mockResolvedValue([{albumId: 'a1', name: 'Birthday', photoCount: 0, coverFilename: ''}]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        let finishAdd!: (value: unknown) => void;
        let finishDelete!: (value: unknown) => void;
        mocks.post.mockImplementation((url: string) => new Promise(resolve => {
            if (url.endsWith('/photos/add')) finishAdd = resolve;
            else finishDelete = resolve;
        }));
        mocks.get.mockClear();
        await act(async () => { store.addPhotosToAlbum('a1', ['p0.jpg']); });
        await act(async () => { store.deleteAlbum('a1'); });
        await act(async () => { finishAdd({album: {id: 'a1', name: 'Birthday', photoCount: 1}, added: ['p0.jpg']}); });
        expect(store.albums).toEqual([]);
        expect(mocks.get.mock.calls.filter(([url]) => String(url).startsWith('/albums/a1'))).toHaveLength(0);
        await act(async () => { finishDelete({deletedAlbums: ['a1']}); });
    });

    it.each(['Remote', 'Unnamed 1'])('keeps reconciled person name %s after a later rename fails', async (remoteName) => {
        const actual = await vi.importActual<typeof import('../../services/faceService')>('../../services/faceService');
        mocks.labelPerson.mockImplementation(actual.default.labelPerson);
        mocks.get.mockResolvedValue({ available: true, rows: [
            { personId: 'p1', name: 'Original', isNamed: true, faceCount: 1 },
        ] });
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchPeople(); await store.openPerson('p1'); });
        await act(async () => { store.renamePerson('p1', 'First'); });
        await waitFor(() => expect(store.people[0]?.name).toBe('First'));
        mocks.postTools.mockResolvedValue({ libraryId: JSON.parse(pendingEditScope())[1],
            rows: [{ kind: 'person', id: 'p1', values: { name: remoteName } }] });
        await act(async () => {
            await (await import('../../services/reconcilePendingEdits')).reconcilePendingEdits();
        });
        const expectedName = remoteName === 'Remote' ? remoteName : null;
        expect(store.people[0]?.name).toBe(expectedName);
        mocks.post.mockRejectedValue(new Error('offline'));
        await act(async () => { store.renamePerson('p1', 'Attempt'); });
        await waitFor(() => expect(store.people[0]?.name).not.toBe('Attempt'));
        expect(store.personById('p1')?.name).toBe(expectedName);
        expect(store.people[0]?.name).toBe(expectedName);
        // Remove the paged row so personById falls back to extraPeople.
        mocks.get.mockResolvedValue({ available: true, rows: [], hasMore: false });
        await act(async () => { await store.fetchPeople(); });
        expect(store.people).toEqual([]);
        expect(store.personById('p1')?.name).toBe(expectedName);
    });

    it('shows a later authoritative name even if the optimistic name was never indexed', async () => {
        mocks.get.mockResolvedValue({ available: true, rows: [{ personId: 'p1', name: 'Alice', isNamed: true, faceCount: 1 }] });
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { store.reloadPeople(); });
        await waitFor(() => expect(store.people[0]?.name).toBe('Alice'));
        await act(async () => { store.renamePerson('p1', 'Beatrice'); });
        // labelPerson is mocked above; model the receipt normally created by that service.
        confirmPendingEdit(beginPendingEdit('person', 'p1', { name: 'Beatrice' }));
        mocks.postTools.mockResolvedValue({ libraryId: JSON.parse(pendingEditScope())[1],
            rows: [{ kind: 'person', id: 'p1', values: { name: 'Bob' } }] });
        await act(async () => { store.reloadPeople(); });
        await waitFor(() => expect(store.people[0]?.name).toBe('Bob'));
        await act(async () => { store.reloadPeople(); });
        await waitFor(() => expect(store.people[0]?.name).toBe('Bob'));
    });

    it('loads and scrolls complete tiles without metadata requests', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        const firstPage = store.photos.length;
        expect(firstPage).toBeGreaterThan(0);
        expect(store.photos[0]).toMatchObject({ liked: true, rotation: 90, personIds: ['p1'], tags: ['beach'] });
        act(() => store.loadMorePhotos());
        await waitFor(() => expect(store.photos.length).toBeGreaterThan(firstPage));
        expect(mocks.post).not.toHaveBeenCalled();
    });

    it('a month view keeps its last day and labels shots on the clock where they were taken', async () => {
        const at = (filename: string, captureDate: string) => ({ ...rows()[0], filename, captureDate });
        mocks.index.mockResolvedValue([
            at('last-day.jpg', '2024-01-31T18:00:00+01:00'),
            at('india-late.jpg', '2024-01-15T23:30:00+05:30'),
            at('no-zone.jpg', '2024-01-20T23:45:00'),
            at('february.jpg', '2024-02-01T00:30:00+01:00'),
        ]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        act(() => store.setCaptureRange({ start: '2024-01-01', end: '2024-01-31', label: 'Jan 2024' }));
        await waitFor(() => expect(store.photos.map((p) => p.filename).sort()).toEqual(['india-late.jpg', 'last-day.jpg', 'no-zone.jpg']));
        const label = (name: string) => store.photos.find((p) => p.filename === name)?.dateLabel;
        expect(label('india-late.jpg')).toBe('Jan 15, 2024');
        expect(label('no-zone.jpg')).toBe('Jan 20, 2024');
    });

    it('keeps an edited name visible until the People index catches up', async () => {
        let indexedName = 'Alice';
        mocks.get.mockImplementation(async () => ({ available: true, rows: [
            { personId: 'p1', name: indexedName, isNamed: true, faceCount: 1 },
        ] }));
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchPeople(); });
        await act(async () => { store.renamePerson('p1', 'Beatrice'); });
        expect(store.people[0].name).toBe('Beatrice');
        expect(mocks.poll).toHaveBeenCalledTimes(1);
        await act(async () => { await store.fetchPeople(); });
        expect(store.people[0].name).toBe('Beatrice');
        indexedName = 'Beatrice';
        await act(async () => { await store.fetchPeople(); });
        indexedName = 'Carol'; // A subsequent authoritative edit is not masked forever.
        await act(async () => { await store.fetchPeople(); });
        expect(store.people[0].name).toBe('Carol');
    });

    it('does not let an older People response overwrite a newer refresh', async () => {
        let finish!: (value: unknown) => void;
        const page = (name: string) => ({ available: true, rows: [{ personId: 'p1', name, isNamed: true, faceCount: 1 }] });
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        mocks.get.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
            .mockResolvedValue(page('Latest'));
        let old!: Promise<void>;
        act(() => { old = store.fetchPeople(); });
        await act(async () => { await store.fetchPeople(); });
        await act(async () => { finish(page('Old')); await old; });
        expect(store.people[0].name).toBe('Latest');
    });

    it('keeps the edited person visible if a stale first page no longer includes it', async () => {
        mocks.get.mockResolvedValue({ available: true, rows: [{ personId: 'p1', name: 'Alice', isNamed: true, faceCount: 1 }] });
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchPeople(); });
        await act(async () => { store.renamePerson('p1', 'Beatrice'); });
        mocks.get.mockResolvedValue({ available: true, rows: [], total: 1, hasMore: true });
        await act(async () => { await store.fetchPeople(); });
        expect(store.people).toEqual([expect.objectContaining({ id: 'p1', name: 'Beatrice' })]);
    });

    it('rolls back failed naming but an older failure cannot undo a newer edit', async () => {
        mocks.get.mockResolvedValue({ available: true, rows: [{ personId: 'p1', name: 'Alice', isNamed: true, faceCount: 1 }] });
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchPeople(); });
        mocks.labelPerson.mockRejectedValueOnce(new Error('offline'));
        await act(async () => { store.renamePerson('p1', 'Failed'); });
        expect(store.people[0].name).toBe('Alice');
        let fail!: (error: Error) => void;
        mocks.labelPerson.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject; }));
        act(() => { store.renamePerson('p1', 'Older'); });
        await act(async () => { store.renamePerson('p1', 'Latest'); });
        await act(async () => { fail(new Error('older save failed')); });
        expect(store.people[0].name).toBe('Latest');
    });

    it('wakes completion polling after rating and like saves', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.ratePhotos(['p0.jpg'], 5); });
        expect(mocks.poll).toHaveBeenCalledTimes(1);
        await act(async () => { store.toggleLike('p0.jpg'); });
        expect(mocks.poll).toHaveBeenCalledTimes(2);
    });

    it('confirms only saved bulk ratings and rolls back the failed files', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        mocks.post.mockResolvedValueOnce({rated: ['p0.jpg'], errors: ['p1.jpg: Could not save rating']});
        await act(async () => { store.ratePhotos(['p0.jpg', 'p1.jpg'], 5); });
        expect(store.photoById('p0.jpg')?.rating).toBe(5);
        expect(store.photoById('p1.jpg')?.rating).toBe(3);
        await act(async () => { store.reloadPhotos(); });
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photoById('p0.jpg')?.rating).toBe(5);
        expect(store.photoById('p1.jpg')?.rating).toBe(3);
    });

    describe('a large selection queued as a server job', () => {
        const queueRating = async (names: string[], rating = 5) => {
            mocks.post.mockResolvedValueOnce({ status: 'queued', jobId: 'job-r', accepted: names.length, rated: [] });
            render(<StoreProvider><Probe /></StoreProvider>);
            await waitFor(() => expect(store.photosLoading).toBe(false));
            await act(async () => { store.ratePhotos(names, rating); });
            await waitFor(() => expect(mocks.track).toHaveBeenCalledTimes(1));
        };
        const end = async (view: Record<string, unknown>) => {
            await act(async () => { mocks.track.mock.calls[0][1].onSettled({ jobId: 'job-r', ...view }); });
        };

        it('shows the rating at once and follows the job', async () => {
            await queueRating(['p0.jpg', 'p1.jpg']);
            expect(mocks.track).toHaveBeenCalledWith('job-r', expect.objectContaining({ label: 'Rating 2 photos…' }));
            expect(store.photoById('p1.jpg')?.rating).toBe(5);
        });

        it('says the rating is saved when the job ends well', async () => {
            await queueRating(['p0.jpg', 'p1.jpg']);
            await end({ status: 'done', failedItems: 0 });
            expect(store.toasts.map((t) => t.message)).toContain('Rated 2 photos');
            expect(store.photoById('p1.jpg')?.rating).toBe(5);
        });

        it('puts back only the photos the job could not rate', async () => {
            mocks.failed.mockResolvedValue(['p1.jpg']);
            await queueRating(['p0.jpg', 'p1.jpg']);
            await end({ status: 'partial', failedItems: 1, hasFailedList: true });
            await waitFor(() => expect(store.photoById('p1.jpg')?.rating).toBe(3));
            expect(store.photoById('p0.jpg')?.rating).toBe(5);
            expect(store.toasts.map((t) => t.message)).toContain('Rated 1 of 2 photos');
        });

        it('puts every photo back when the job fails', async () => {
            await queueRating(['p0.jpg', 'p1.jpg']);
            await end({ status: 'failed', failedItems: 0 });
            expect(store.photoById('p0.jpg')?.rating).toBe(3);
            expect(store.photoById('p1.jpg')?.rating).toBe(3);
            expect(store.toasts.map((t) => t.message)).toContain('Couldn’t save the rating');
        });

        it('follows a queued date the same way', async () => {
            mocks.post.mockResolvedValueOnce({ status: 'queued', jobId: 'job-r', accepted: 2, updated: [] });
            render(<StoreProvider><Probe /></StoreProvider>);
            await waitFor(() => expect(store.photosLoading).toBe(false));
            await act(async () => { store.setPhotoDate(['p0.jpg', 'p1.jpg'], '2020-05-01'); });
            await waitFor(() => expect(mocks.track).toHaveBeenCalledTimes(1));
            expect(mocks.track).toHaveBeenCalledWith('job-r', expect.objectContaining({ label: 'Setting the date on 2 photos…' }));
            await end({ status: 'done', failedItems: 0 });
            expect(store.toasts.map((t) => t.message)).toContain('Dated 2 photos');
        });
    });

    it('does not retain an optimistic rating when no file was saved', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        mocks.post.mockResolvedValueOnce({rated: [], success: false});
        await act(async () => { store.ratePhotos(['p0.jpg'], 5); });
        expect(store.photoById('p0.jpg')?.rating).toBe(3);
    });

    it('resends the same desired like state after an ambiguous failure', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        mocks.post.mockRejectedValueOnce(new Error('response lost after commit'));
        await act(async () => { store.toggleLike('p0.jpg'); });
        expect(store.photoById('p0.jpg')?.liked).toBe(true);
        mocks.post.mockResolvedValueOnce({liked: false, likes: 0});
        await act(async () => { store.toggleLike('p0.jpg'); });
        const likes = mocks.post.mock.calls.filter(([path]) => path.endsWith('/like'));
        expect(likes.map(([, data]) => data)).toEqual([{liked: false}, {liked: false}]);
        expect(store.photoById('p0.jpg')?.liked).toBe(false);
    });

    it('date jumps and rating filters stay index-only', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { await store.jumpToGalleryDate('2026-01-01'); });
        act(() => store.setGalleryRating(3));
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photos.length).toBeGreaterThan(0);
        expect(mocks.post).not.toHaveBeenCalled();
        expect(mocks.get.mock.calls.map(([path]) => path)).not.toContain('/photos');
    });

    // A library too large for the client index: the server pages it, 100 at a time without a token.
    const servePages = (total: number) => {
        mocks.index.mockResolvedValue(null);
        mocks.get.mockImplementation(async (url: string) => {
            if (!url.startsWith('/photos?')) return { years: {} };
            const query = new URLSearchParams(url.split('?')[1]);
            const offset = Number(query.get('offset'));
            const length = Math.max(0, Math.min(Number(query.get('limit')), total - offset));
            return { total, photos: Array.from({ length }, (_, i) => ({ filename: `p${offset + i}.jpg` })) };
        });
    };
    const pageRequests = () => mocks.get.mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith('/photos?'));

    it('sends the media filter to the server when the server pages the gallery', async () => {
        servePages(40);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photos).toHaveLength(40), { timeout: 10000 });
        mocks.get.mockClear();
        await act(async () => { store.setMediaFilter('video'); });
        await waitFor(() => expect(pageRequests()).toHaveLength(1), { timeout: 10000 });
        expect(pageRequests()[0]).toContain('&media=video');
    }, 30000);

    it('keeps the loaded tiles when a refresh re-reads a server-paged gallery', async () => {
        servePages(1000);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photos).toHaveLength(100), { timeout: 10000 });
        await act(async () => { store.loadMorePhotos(); });
        await waitFor(() => expect(store.photos).toHaveLength(200), { timeout: 10000 });
        mocks.get.mockClear();
        await act(async () => { store.reloadPhotos(); });
        await waitFor(() => expect(pageRequests()).toHaveLength(1), { timeout: 10000 });
        expect(pageRequests()[0]).toContain('offset=0&limit=200');
        await waitFor(() => expect(store.photos).toHaveLength(200), { timeout: 10000 });
        expect(store.hasMorePhotos).toBe(true);
    }, 30000);

    it('keeps proxy thumbnails working without fetching tile metadata', async () => {
        mocks.token.mockResolvedValue(null);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photos[0].thumbnailUrl).toMatch(/^\/api\/photos\/thumbnail\//);
        expect(mocks.post).not.toHaveBeenCalled();
    });

    it('uses enrichment for older snapshots during schema migration', async () => {
        mocks.index.mockResolvedValue(rows().slice(0, 1).map(({ gallery, ...row }) => row));
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(mocks.post).toHaveBeenCalledWith('/api/photos/lookup-batch', expect.objectContaining({ directMedia: true }));
    });

    it('keeps a saved rating through navigation-style refetch and provider remount before the index rebuilds', async () => {
        const mounted = render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { store.ratePhotos(['p0.jpg'], 5); });
        await act(async () => { store.reloadPhotos(); });
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photoById('p0.jpg')?.rating).toBe(5);
        mounted.unmount();
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        expect(store.photos.find(photo => photo.id === 'p0.jpg')?.rating).toBe(5);
    });

    it('shows a pending name from beyond the first indexed page without skipping the next page', async () => {
        confirmPendingEdit(beginPendingEdit('person', 'late-person', { name: 'New name' }));
        const page = Array.from({ length: 120 }, (_, n) => ({ personId: `person-${n}`, name: 'Known', isNamed: true, faceCount: 1 }));
        const late = { personId: 'late-person', name: 'Unnamed 121', isNamed: false, faceCount: 1 };
        mocks.get.mockImplementation(async (url: string) => {
            if (!url.startsWith('/api/persons/page')) return { years: {} };
            if (url.includes('ids=')) return { available: true, sourceVersion: 'v1', rows: [late] };
            return { available: true, sourceVersion: 'v1', rows: url.includes('offset=120') ? [late] : page, total: 121, hasMore: !url.includes('offset=120') };
        });
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchPeople(); });
        expect(store.people.find(person => person.id === 'late-person')?.name).toBe('New name');
        await act(async () => { store.loadMorePeople(); });
        expect(mocks.get.mock.calls.some(([url]) => String(url).includes('offset=120'))).toBe(true);
        expect(store.people.filter(person => person.id === 'late-person')).toHaveLength(1);
    });

    it('maps all tile fields directly from the index', () => {
        expect(galleryIndexPhoto(rows()[0], null)).toMatchObject({
            liked: true, rotation: 90, thumbnailRotation: 0, tags: ['beach'],
            personIds: ['p1'], processing: { thumbnail: 'done' },
        });
    });

    it('carries a Live Photo clip from the index row to the tile', () => {
        const row = rows()[0];
        expect(galleryIndexPhoto({ ...row, gallery: { ...row.gallery, liveClip: 'p0.mov' } }, null).liveClip).toBe('p0.mov');
        expect('liveClip' in galleryIndexPhoto(row, null)).toBe(false);
    });

    it('reuses loaded albums on repeat visits, including an empty list', async () => {
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { await store.fetchAlbums(); });
        expect(store.albumsLoading).toBe(false);
        await act(async () => { await store.fetchAlbums(); });
        expect(mocks.albumsIndex).toHaveBeenCalledTimes(1);
        expect(mocks.get.mock.calls.some(([path]) => path === '/albums')).toBe(false);
    });

    it('shares overlapping album loads and keeps loaded albums visible during forced refresh', async () => {
        mocks.albumsIndex.mockResolvedValue([{ albumId: 'a1', name: 'Trip', photoCount: 2 }]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { await store.fetchAlbums(); });
        let resolve!: (value: unknown[]) => void;
        mocks.albumsIndex.mockImplementation(() => new Promise(r => { resolve = r; }));
        let first!: Promise<void>;
        let second!: Promise<void>;
        act(() => { first = store.fetchAlbums(true); second = store.fetchAlbums(); });
        expect(first).toBe(second);
        expect(store.albumsLoading).toBe(false);
        expect(store.albums[0].name).toBe('Trip');
        await act(async () => { resolve([{ albumId: 'a1', name: 'Renamed', photoCount: 2 }]); await first; });
        expect(store.albums[0].name).toBe('Renamed');
        expect(mocks.albumsIndex).toHaveBeenCalledTimes(2);
    });

    it('refreshes again if invalidation arrives during an in-flight read', async () => {
        let resolve!: (value: unknown[]) => void;
        mocks.albumsIndex.mockImplementationOnce(() => new Promise(r => { resolve = r; }))
            .mockResolvedValue([{ albumId: 'a1', name: 'Latest', photoCount: 1 }]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        let request!: Promise<void>;
        act(() => { request = store.fetchAlbums(); store.reloadAlbums(); });
        await act(async () => { resolve([]); await request; });
        expect(mocks.albumsIndex).toHaveBeenCalledTimes(2);
        expect(store.albums[0].name).toBe('Latest');
    });

    it('uses legacy data without repeating cold-index waits on warm refreshes', async () => {
        mocks.albumsIndex.mockResolvedValue([{ albumId: 'a1', name: 'Trip', photoCount: 2 }]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { await store.fetchAlbums(); });
        mocks.albumsIndex.mockClear().mockResolvedValue(null);
        mocks.get.mockResolvedValue({ albums: [{ id: 'a1', name: 'Legacy', photoCount: 2 }] });
        await act(async () => { await store.fetchAlbums(true); });
        expect(mocks.albumsIndex).toHaveBeenCalledTimes(1);
        expect(store.albums[0].name).toBe('Legacy');
        await act(async () => { await store.fetchAlbums(); });
        expect(mocks.albumsIndex).toHaveBeenCalledTimes(1);
    });

    it('retains cached albums on refresh failure and allows an explicit retry', async () => {
        mocks.albumsIndex.mockResolvedValue([{ albumId: 'a1', name: 'Trip', photoCount: 2 }]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { await store.fetchAlbums(); });
        mocks.albumsIndex.mockResolvedValue(null);
        mocks.get.mockRejectedValue(new Error('offline'));
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums[0].name).toBe('Trip');
        expect(store.albumsLoading).toBe(false);
        mocks.albumsIndex.mockResolvedValue([]);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums).toEqual([]);
    });

    it('revalidates an older list in the background after the navigation cache expires', async () => {
        const now = Date.now();
        const clock = vi.spyOn(Date, 'now').mockReturnValue(now);
        render(<StoreProvider><Probe /></StoreProvider>);
        await waitFor(() => expect(store.photosLoading).toBe(false));
        await act(async () => { await store.fetchAlbums(); });
        clock.mockReturnValue(now + 60001);
        await act(async () => { await store.fetchAlbums(); });
        expect(mocks.albumsIndex).toHaveBeenCalledTimes(2);
        expect(store.albumsLoading).toBe(false);
    });

    it('audit: a tombstoned album resolves to not-found instead of spinning forever', async () => {
        // A distinct id from the standalone 'a1' tests below this describe
        // block, which don't get this describe's beforeEach reset.
        beginAlbumDelete('zz1');
        render(<StoreProvider><Probe /><AlbumsPage /></StoreProvider>);
        await act(async () => { store.navigate('albums', { albumId: 'zz1' }); });
        await waitFor(() => expect(store.isAlbumMissing('zz1')).toBe(true));
        expect(screen.queryByText('Opening album…')).toBeNull();
        expect(screen.getByText('Album not found')).toBeTruthy();
        expect(mocks.get.mock.calls.some(([url]) => String(url).startsWith('/albums/zz1'))).toBe(false);
    });

    it('audit: rename/share/revoke are no-ops against a stale, already-tombstoned album', async () => {
        mocks.albumsIndex.mockResolvedValue([{ albumId: 'zz2', name: 'Old', photoCount: 1, coverFilename: '' }]);
        render(<StoreProvider><Probe /></StoreProvider>);
        await act(async () => { await store.fetchAlbums(true); });
        expect(store.albums.some(a => a.id === 'zz2')).toBe(true);
        // Simulates a cross-tab/device delete whose tombstone synced here
        // (via the storage event listener) before this tab's own `albums`
        // state was pruned by its next loadAlbums() pass.
        beginAlbumDelete('zz2');
        mocks.post.mockClear();
        await act(async () => { store.renameAlbum('zz2', 'New name'); });
        await act(async () => { await store.shareAlbum('zz2', { expiresInDays: 7 }); });
        await act(async () => { await store.revokeAlbum('zz2'); });
        expect(mocks.post).not.toHaveBeenCalled();
    });
});
// Append this test to a copy of store.gallery.test.tsx to reuse its controlled service fixtures.
it('opening an older album request cannot undo a successful rename', async () => {
    mocks.albumsIndex.mockResolvedValue([{ albumId: 'a1', name: 'Old', photoCount: 0, coverFilename: '' }]);
    mocks.index.mockResolvedValue(rows());
    mocks.token.mockResolvedValue({ baseUrl: 'https://storage.invalid', sas: 'token' });
    mocks.post.mockResolvedValue({ success: true });
    render(<StoreProvider><Probe /></StoreProvider>);
    await act(async () => { store.reloadAlbums(); });
    await waitFor(() => expect(store.albumById('a1')?.name).toBe('Old'));
    let finish!: (value: unknown) => void;
    mocks.get.mockImplementation((url: string) => url.startsWith('/albums/a1?')
        ? new Promise(resolve => { finish = resolve; }) : Promise.resolve({ years: {} }));
    act(() => { store.openAlbum('a1'); });
    await waitFor(() => expect(finish).toBeDefined());
    await act(async () => { store.renameAlbum('a1', 'New'); });
    await waitFor(() => expect(store.albumById('a1')?.name).toBe('New'));
    await act(async () => { finish({ album: { id: 'a1', name: 'Old', photoCount: 0 }, photos: [] }); });
    expect(store.albumById('a1')?.name).toBe('New');
    cleanup();
});
// Append to a temporary copy of store.gallery.test.tsx in the same directory to reuse its fixtures.
it('finds a pending rename beyond the enrichment budget when the search matches only that name', async () => {
    __resetPendingEditsForTests();
    mocks.postTools.mockReset().mockRejectedValue(new Error('Source temporarily unavailable'));
    mocks.index.mockResolvedValue(rows()); mocks.albumsIndex.mockResolvedValue([]);
    mocks.token.mockResolvedValue({ baseUrl: 'https://storage.invalid', sas: 'token' });
    for (let n = 0; n < 101; n++) confirmPendingEdit(beginPendingEdit('person', 'pending-' + n, { name: 'New Name ' + n }));
    mocks.get.mockImplementation(async (url: string) => {
        const ids = new URL(url, 'https://test.invalid').searchParams.get('ids');
        if (ids) return { available: true, sourceVersion: 'v1', rows: ids.split(',').map(personId => ({
            personId, name: 'Unnamed 1', isNamed: false, faceCount: 1,
        })) };
        return { available: true, sourceVersion: 'v1', rows: [], total: 101 };
    });
    render(<StoreProvider><Probe /></StoreProvider>);
    let result: Awaited<ReturnType<typeof store.searchPeople>> = [];
    await act(async () => { result = await store.searchPeople('New Name 100'); });
    expect(result.map(person => person.id)).toContain('pending-100');
    cleanup();
});

it('filters renamed-away People search rows and respects the requested result limit', async () => {
    __resetPendingEditsForTests();
    mocks.postTools.mockReset().mockRejectedValue(new Error('Source temporarily unavailable'));
    mocks.index.mockResolvedValue(rows()); mocks.albumsIndex.mockResolvedValue([]);
    mocks.token.mockResolvedValue({ baseUrl: 'https://storage.invalid', sas: 'token' });
    confirmPendingEdit(beginPendingEdit('person', 'renamed-away', { name: 'Other' }));
    for (let n = 0; n < 101; n++) confirmPendingEdit(beginPendingEdit('person', `pending-${n}`, { name: `Alice ${n}` }));
    const batches: string[][] = [];
    mocks.get.mockImplementation(async (url: string) => {
        const ids = new URL(url, 'https://test.invalid').searchParams.get('ids');
        if (ids) {
            batches.push(ids.split(','));
            return { available: true, sourceVersion: 'v1', rows: ids.split(',').map(personId => ({
                personId, name: 'Unnamed 1', isNamed: false, faceCount: 1,
            })) };
        }
        return { available: true, sourceVersion: 'v1', rows: [{ personId: 'renamed-away', name: 'Alice', isNamed: true, faceCount: 1 }] };
    });
    render(<StoreProvider><Probe /></StoreProvider>);
    let result: Awaited<ReturnType<typeof store.searchPeople>> = [];
    await act(async () => { result = await store.searchPeople('Alice', 1); });
    expect(result).toHaveLength(1);
    expect(result[0].id).not.toBe('renamed-away');
    expect(result[0].name).toContain('Alice');
    expect(batches).toHaveLength(2);
    expect(batches.every(batch => batch.length <= 50)).toBe(true);
    expect(batches.flat()).toHaveLength(100);
    cleanup();
});
