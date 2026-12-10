import React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), albumsIndex: vi.fn(), confirm: vi.fn() }));
vi.mock('../../../services/apiClient', () => ({ get: mocks.get, post: mocks.post, postTools: vi.fn() }));
vi.mock('../../../services/localSortIndex', () => ({
    getLocalSortIndex: vi.fn().mockResolvedValue([]), invalidateLocalSortIndex: vi.fn(), isServerPagedLibrary: () => false,
    patchLocalSortIndexRow: vi.fn(), getCachedSortThumb: () => undefined, getCachedSortPreview: () => undefined, getCachedSortOriginal: () => undefined, removeLocalSortIndexRows: vi.fn(), clearLocalSortIndexRemovals: vi.fn(),
}));
vi.mock('../../../services/mediaToken', () => ({
    getMediaToken: vi.fn().mockResolvedValue(null), getCachedMediaToken: () => null, thumbnailUrlForBlob: () => '',
}));
vi.mock('../../../services/backgroundRequestQueue', () => ({ enqueueBackgroundRequest: (task: () => Promise<unknown>) => task() }));
vi.mock('../../../services/indexBuilding', () => ({ reportIndexBuilding: vi.fn(), onIndexReady: () => () => {} }));
vi.mock('../../../services/faceService', () => ({ default: {} }));
vi.mock('../../../services/libraryClient', () => ({}));
vi.mock('../../../services/thumbnailAccessCache', () => ({ resolveThumbnailAccessUrls: vi.fn() }));
vi.mock('../../../services/localAlbumsIndex', () => ({ getLocalAlbumsIndex: mocks.albumsIndex, invalidateLocalAlbumsIndex: vi.fn() }));
vi.mock('../../../services/localPeopleIndex', () => ({ invalidateLocalPeopleIndex: vi.fn() }));
vi.mock('../../../services/jobNotifications', () => ({ requestJobPoll: vi.fn() }));
vi.mock('../../../services/imageClient', () => ({ useProtectedBlobUrls: () => ({}) }));
vi.mock('../../../components/shared/dialogs', () => ({ confirmDialog: mocks.confirm, promptDialog: vi.fn() }));
vi.mock('../media', async (orig) => ({ ...(await orig<object>()),
    setPhotoRotation: vi.fn(), preloadMediaAccessUrls: vi.fn(), fetchPhotoMetadata: vi.fn().mockResolvedValue(null), downloadPhoto: vi.fn(),
    useMainMedia: () => ({ url: '', loading: false, progress: 0, status: '' }),
    useVideoSource: () => ({ src: undefined, failed: false, poster: undefined, reportError: vi.fn() }),
    useLiveClipSource: () => undefined,
}));



const shell = vi.hoisted(() => ({ props: null as null | { peek?: { prev?: { src: string } | null; next?: { src: string } | null } } }));
vi.mock('./ViewerShell', () => ({ default: (p: { peek?: unknown }) => { shell.props = p as never; return <div />; } }));
import PhotoViewer from './PhotoViewer';
import { mapPhoto, StoreProvider, useStore } from '../store';
import type { Photo as BackendPhoto } from '../../../types/uiTypes';

let store: ReturnType<typeof useStore>;
function Probe() { store = useStore(); return null; }
const photo = (filename: string) => mapPhoto({ filename, captureDate: '2026-01-01T00:00:00Z', thumbnailUrl: `https://x/${filename}.thumb` } as BackendPhoto, null);

describe('PhotoViewer neighbour peek', () => {
    beforeEach(() => { mocks.get.mockReset().mockResolvedValue({}); mocks.post.mockReset().mockResolvedValue({}); mocks.albumsIndex.mockReset().mockResolvedValue([]); });
    afterEach(() => cleanup());
    it('hands the shell the previous and next photo thumbnails to draw while swiping', async () => {
        render(<StoreProvider><Probe /><PhotoViewer /></StoreProvider>);
        await act(async () => { store.registerPhotos([photo('a.jpg'), photo('b.jpg'), photo('c.jpg')]); });
        await act(async () => { store.openViewer(['a.jpg', 'b.jpg', 'c.jpg'], 1); });
        expect(shell.props?.peek?.prev?.src).toBe('https://x/a.jpg.thumb');
        expect(shell.props?.peek?.next?.src).toBe('https://x/c.jpg.thumb');
    });
});
