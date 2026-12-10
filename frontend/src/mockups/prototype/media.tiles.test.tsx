import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ thumbs: new Map<string, string>() }));
vi.mock('../../services/localSortIndex', () => ({
    getCachedSortOriginal: () => '',
    getCachedSortPreview: () => '',
    getCachedSortThumb: (filename: string) => mocks.thumbs.get(filename) || '',
}));
vi.mock('../../services/mediaToken', () => ({
    getCachedMediaToken: () => ({ baseUrl: 'https://store.invalid/thumbnails', sas: 'sig=1' }),
    getMediaToken: vi.fn(),
    resignMediaUrls: vi.fn(async () => null),
    thumbnailUrlForBlob: (blob: string | undefined, token: { baseUrl: string; sas: string } | null) => (
        blob && token ? `${token.baseUrl}/${blob}?${token.sas}` : ''),
    previewUrlForBlob: () => '',
    imageUrlForBlob: () => '',
}));

import { tileImage } from './media';
import PhotoGrid from './components/PhotoGrid';
import type { Photo } from './types';

vi.mock('./store', () => ({
    isVideoFilename: (name: string) => /\.(mov|mp4)$/i.test(name),
    useStore: () => ({
        selection: [], toggleSelect: vi.fn(), selectMany: vi.fn(), openViewer: vi.fn(),
        selectMode: false, setSelectMode: vi.fn(),
    }),
}));

const photo = (overrides: Partial<Photo> = {}): Photo => ({
    id: 'IMG_1.jpg', filename: 'IMG_1.jpg', swatch: 's1', dateLabel: '', year: 2026, rating: 0,
    liked: false, placeId: null, personIds: [], tags: [], ...overrides,
});
const THUMB = 'https://store.invalid/thumbnails/abc?sig=1';

afterEach(() => {
    cleanup();
    mocks.thumbs.clear();
});

describe('tileImage', () => {
    it('shows the thumbnail, turned by what was rotated beyond its baked turn', () => {
        expect(tileImage(photo({ rotation: 90, thumbnailRotation: 90 }), THUMB)).toEqual({ src: THUMB, style: undefined });
        expect(tileImage(photo({ rotation: 180 }), THUMB)).toEqual({ src: THUMB, style: { transform: 'rotate(180deg)' } });
        expect(tileImage(photo(), undefined)).toBeNull();
    });
});

describe('PhotoGrid', () => {
    it('falls back to the photo list thumbnail link when the index-built link fails', async () => {
        mocks.thumbs.set('IMG_1.jpg', 'legacy-uuid-never-written');
        const listed = 'https://store.invalid/thumbnails/derived/v1/x/thumbnail/h.jpg?sig=own';
        render(<PhotoGrid photos={[photo({ thumbnailUrl: listed })]} />);
        const img = screen.getByRole('img') as HTMLImageElement;
        expect(img.getAttribute('src')).toBe('https://store.invalid/thumbnails/legacy-uuid-never-written?sig=1');
        fireEvent.error(img);
        await waitFor(() => expect((screen.getByRole('img') as HTMLImageElement).getAttribute('src')).toBe(listed));
        fireEvent.error(screen.getByRole('img'));
        await waitFor(() => expect(screen.queryByRole('img')).toBeNull());
    });

    beforeEach(() => {
        mocks.thumbs.set('IMG_1.jpg', 'abc');
        mocks.thumbs.set('IMG_2.jpg', 'def');
    });

    it('renders one plain image per photo, with no srcset', () => {
        render(<PhotoGrid photos={[photo(), photo({ id: 'IMG_2.jpg', filename: 'IMG_2.jpg' })]} />);
        const [first, second] = screen.getAllByRole('img') as HTMLImageElement[];
        expect(first.getAttribute('src')).toBe(THUMB);
        expect(first.getAttribute('srcset')).toBeNull();
        expect(second.getAttribute('src')).toBe('https://store.invalid/thumbnails/def?sig=1');
    });
});
