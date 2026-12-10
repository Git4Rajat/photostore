import React from 'react';
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const shell = vi.hoisted(() => ({ props: null as null | { peek?: { prev?: { src: string; style?: { transform?: string } } | null; next?: { src: string } | null } } }));
vi.mock('./ViewerShell', () => ({ default: (p: unknown) => { shell.props = p as never; return <div />; } }));
import PublicPhotoViewer from './PublicPhotoViewer';

const photos = [
    { filename: 'a.jpg', url: 'https://x/a.jpg', previewUrl: 'https://x/a.prev', thumbnailUrl: 'https://x/a.thumb', rotation: 90 },
    { filename: 'b.jpg', url: 'https://x/b.jpg', previewUrl: 'https://x/b.prev' },
    { filename: 'c.mov', url: 'https://x/c.mov', thumbnailUrl: 'https://x/c.thumb' },
];

describe('PublicPhotoViewer neighbour peek', () => {
    afterEach(() => cleanup());
    it('hands the shell the neighbours to draw beside the photo while swiping', () => {
        render(<PublicPhotoViewer photos={photos} index={1} onClose={() => {}} onIndexChange={() => {}} />);
        // A photo peeks as its preview, turned as it is turned; a video as its thumbnail.
        expect(shell.props?.peek?.prev?.src).toBe('https://x/a.prev');
        expect(shell.props?.peek?.prev?.style?.transform).toBe('rotate(90deg)');
        expect(shell.props?.peek?.next?.src).toBe('https://x/c.thumb');
    });
    it('has nothing to peek past the ends', () => {
        render(<PublicPhotoViewer photos={photos} index={0} onClose={() => {}} onIndexChange={() => {}} />);
        expect(shell.props?.peek?.prev).toBeNull();
    });
});
