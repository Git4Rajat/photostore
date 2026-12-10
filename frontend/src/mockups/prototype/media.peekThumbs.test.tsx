import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ resolve: vi.fn(), cached: new Map<string, string>() }));
vi.mock('../../services/localSortIndex', () => ({
    getCachedSortOriginal: () => '', getCachedSortPreview: () => '', getCachedSortThumb: () => '',
}));
vi.mock('../../services/mediaToken', () => ({
    getCachedMediaToken: () => null, getMediaToken: vi.fn(), thumbnailUrlForBlob: () => '', previewUrlForBlob: () => '', imageUrlForBlob: () => '',
}));
vi.mock('../../services/thumbnailAccessCache', () => ({
    resolveThumbnailAccessUrls: mocks.resolve,
    getCachedThumbnailAccessUrl: (f: string) => mocks.cached.get(f),
}));
vi.mock('../../services/authClient', () => ({ isAuthEnabled: () => true }));

import { usePhotoThumbnails } from './media';
import type { Photo } from './types';

// An iPhone library: HEIC stills carry no listing thumbnail URL, so each needs a minted access URL.
const heic = (filename: string): Photo => ({
    id: filename, filename, swatch: 's1', dateLabel: '', year: 2026, rating: 0, liked: false, placeId: null,
    personIds: [], tags: [], thumbnailUrl: '',
});
const sas = (f: string) => `https://acct.blob.core.windows.net/thumbs/${f}.jpg?se=2099-01-01T00:00:00Z&sig=x`;

describe('thumbnails for HEIC neighbours (the viewer peek)', () => {
    beforeEach(() => { mocks.cached.clear(); mocks.resolve.mockReset().mockResolvedValue(new Map()); });
    afterEach(() => vi.useRealTimers());

    it('is ready on the first render when the gallery grid already resolved it', () => {
        mocks.cached.set('IMG_1.HEIC', sas('IMG_1'));
        const { result } = renderHook(() => usePhotoThumbnails([heic('IMG_1.HEIC')]));
        expect(result.current['IMG_1.HEIC']).toBe(sas('IMG_1'));
    });

    it('mints a thumbnail that is not cached, and shows it once it arrives', async () => {
        mocks.resolve.mockResolvedValue(new Map([['IMG_2.HEIC', sas('IMG_2')]]));
        const { result } = renderHook(() => usePhotoThumbnails([heic('IMG_2.HEIC')]));
        expect(result.current['IMG_2.HEIC']).toBeUndefined();
        await act(async () => { await Promise.resolve(); });
        expect(result.current['IMG_2.HEIC']).toBe(sas('IMG_2'));
    });

    it('keeps a result that lands after the viewer has already stepped on', async () => {
        let release: (m: Map<string, string>) => void = () => {};
        mocks.resolve.mockImplementationOnce(() => new Promise((r) => { release = r; }));
        const { result, rerender } = renderHook(({ names }) => usePhotoThumbnails(names.map(heic)), { initialProps: { names: ['IMG_3.HEIC'] } });
        rerender({ names: ['IMG_4.HEIC'] });
        await act(async () => { release(new Map([['IMG_3.HEIC', sas('IMG_3')]])); });
        rerender({ names: ['IMG_3.HEIC'] }); // and back again
        expect(result.current['IMG_3.HEIC']).toBe(sas('IMG_3'));
    });

    it('asks again for a thumbnail that was not made yet', async () => {
        const { rerender } = renderHook(({ names }) => usePhotoThumbnails(names.map(heic)), { initialProps: { names: ['IMG_5.HEIC'] } });
        await act(async () => { await Promise.resolve(); });
        expect(mocks.resolve).toHaveBeenCalledTimes(1);
        rerender({ names: ['IMG_5.HEIC', 'IMG_6.HEIC'] });
        await act(async () => { await Promise.resolve(); });
        expect(mocks.resolve).toHaveBeenLastCalledWith(expect.arrayContaining(['IMG_5.HEIC']));
    });
});
