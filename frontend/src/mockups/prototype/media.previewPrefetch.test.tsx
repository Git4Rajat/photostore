import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ fetchBlob: vi.fn(), revoke: vi.fn() }));
vi.mock('../../services/localSortIndex', () => ({
    getCachedSortOriginal: () => '', getCachedSortPreview: () => '', getCachedSortThumb: (f: string) => `t/${f}`,
}));
vi.mock('../../services/mediaToken', () => ({
    getCachedMediaToken: () => 'tok', getMediaToken: vi.fn(),
    thumbnailUrlForBlob: (b: string) => `https://s/thumb/${b}`,
    previewUrlForBlob: (b: string) => `https://s/preview/${b}`,
    imageUrlForBlob: (b: string) => `https://s/image/${b}`,
}));
vi.mock('../../services/imageClient', () => ({
    fetchProtectedBlobUrl: mocks.fetchBlob,
    fetchProtectedBlobUrlWithProgress: mocks.fetchBlob,
    ProtectedFetchError: class extends Error { status = 0; },
}));
vi.mock('../../services/authClient', () => ({ isAuthEnabled: () => true }));

import { useMainMedia, usePreviewPrefetch } from './media';
import type { Photo } from './types';

const photo = (filename: string): Photo => ({
    id: filename, filename, swatch: 's1', dateLabel: '', year: 2026, rating: 0, liked: false, placeId: null,
    personIds: [], tags: [], thumbnailUrl: '',
});
const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

describe('preview prefetch (no loading when swiping on)', () => {
    beforeEach(() => {
        mocks.fetchBlob.mockReset().mockImplementation(async (target: string) => `blob:${target}`);
        mocks.revoke.mockReset();
        URL.revokeObjectURL = mocks.revoke;
    });

    it('fetches the previews of the photos around the one on screen and hands them back', async () => {
        const { result } = renderHook(() => usePreviewPrefetch([photo('A.jpg'), photo('B.HEIC')]));
        await flush();
        expect(result.current['A.jpg']).toBe('blob:https://s/preview/t/A.jpg');
        expect(result.current['B.HEIC']).toBe('blob:https://s/preview/t/B.HEIC');
    });

    it('steps onto a prefetched photo with its picture on the very first render, and no new fetch', async () => {
        renderHook(() => usePreviewPrefetch([photo('C.jpg')]));
        await flush();
        const calls = mocks.fetchBlob.mock.calls.length;
        const { result } = renderHook(() => useMainMedia(photo('C.jpg'), false));
        expect(result.current.url).toBe('blob:https://s/preview/t/C.jpg');
        expect(result.current.loading).toBe(false);
        await flush();
        expect(mocks.fetchBlob.mock.calls.length).toBe(calls);
    });

    it('uses a prefetch that is still in flight instead of fetching the same preview twice', async () => {
        let release: (url: string) => void = () => {};
        mocks.fetchBlob.mockImplementationOnce(() => new Promise<string>((r) => { release = r; }));
        renderHook(() => usePreviewPrefetch([photo('D.jpg')]));
        const { result } = renderHook(() => useMainMedia(photo('D.jpg'), false));
        await flush();
        expect(mocks.fetchBlob).toHaveBeenCalledTimes(1);
        await act(async () => { release('blob:d'); });
        await flush();
        expect(result.current.url).toBe('blob:d');
        expect(mocks.fetchBlob).toHaveBeenCalledTimes(1);
    });

    it('leaves a cached picture alone when the viewer moves on (the cache owns it)', async () => {
        renderHook(() => usePreviewPrefetch([photo('E.jpg'), photo('F.jpg')]));
        await flush();
        const { rerender, unmount } = renderHook(({ f }) => useMainMedia(photo(f), false), { initialProps: { f: 'E.jpg' } });
        rerender({ f: 'F.jpg' });
        unmount();
        expect(mocks.revoke).not.toHaveBeenCalledWith('blob:https://s/preview/t/E.jpg');
    });
});
