import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import PublicPhotoViewer from './PublicPhotoViewer';
import { resolveApiUrl } from '../../../services/apiClient';

const photos = [
    { filename: 'a.jpg', url: 'https://x/a.jpg', previewUrl: 'https://x/a-preview.jpg', rawFullPreviewUrl: 'https://x/a-full.jpg' },
    { filename: 'b.jpg', url: 'https://x/b.jpg', previewUrl: 'https://x/b-preview.jpg' },
    { filename: 'c.mp4', url: 'https://x/c.mp4', thumbnailUrl: 'https://x/c-thumb.jpg' },
];

describe('PublicPhotoViewer', () => {
    it('shows the preview, steps with the keyboard and closes on Escape', () => {
        const onClose = vi.fn();
        const onIndexChange = vi.fn();
        render(<PublicPhotoViewer photos={photos} index={0} onClose={onClose} onIndexChange={onIndexChange} />);
        expect(screen.getByAltText('a.jpg').getAttribute('src')).toBe('https://x/a-preview.jpg');
        expect(screen.getByText('1 / 3')).toBeTruthy();
        fireEvent.keyDown(document, { key: 'ArrowRight' });
        expect(onIndexChange).toHaveBeenCalledWith(1);
        fireEvent.keyDown(document, { key: 'Escape' });
        expect(onClose).toHaveBeenCalled();
    });

    it('does not step past either end', () => {
        const onIndexChange = vi.fn();
        render(<PublicPhotoViewer photos={photos} index={0} onClose={vi.fn()} onIndexChange={onIndexChange} />);
        fireEvent.keyDown(document, { key: 'ArrowLeft' });
        expect(onIndexChange).not.toHaveBeenCalled();
    });

    it('switches to the full-resolution URL on FR and plays videos', () => {
        const { rerender } = render(<PublicPhotoViewer photos={photos} index={0} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        fireEvent.click(screen.getByLabelText('Full resolution'));
        expect(screen.getByAltText('a.jpg').getAttribute('src')).toBe('https://x/a-full.jpg');
        rerender(<PublicPhotoViewer photos={photos} index={2} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        expect(document.querySelector('video')?.getAttribute('src')).toBe('https://x/c.mp4#t=0.001');
        expect(screen.queryByLabelText('Full resolution')).toBeNull();
    });

    it('resolves relative /public URLs against the API host instead of the page origin', () => {
        const rel = [{ filename: 'r.jpg', url: '/public/photos/t/r.jpg', previewUrl: '/public/photos/t/preview/r.jpg' }];
        render(<PublicPhotoViewer photos={rel} index={0} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        expect(resolveApiUrl('/public/photos/t/preview/r.jpg')).not.toBe('');
        expect(screen.getByAltText('r.jpg').getAttribute('src')).toBe(resolveApiUrl('/public/photos/t/preview/r.jpg'));
    });

    it('swaps a video that fails before loading for a download fallback, but keeps a player that errors mid-stream', () => {
        const { rerender } = render(<PublicPhotoViewer photos={photos} index={2} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        const video = document.querySelector('video') as HTMLVideoElement;
        expect(screen.queryByLabelText('Zoom in')).toBeNull();

        Object.defineProperty(video, 'readyState', { value: HTMLMediaElement.HAVE_METADATA, configurable: true });
        fireEvent.error(video);
        expect(document.querySelector('video')).not.toBeNull();

        Object.defineProperty(video, 'readyState', { value: 0, configurable: true });
        fireEvent.error(video);
        expect(document.querySelector('video')).toBeNull();
        expect(screen.getByText(/can.t be played in your browser/)).toBeTruthy();
        expect(screen.getByText('Download original')).toBeTruthy();

        // Stepping to another photo clears the failure.
        rerender(<PublicPhotoViewer photos={photos} index={0} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        expect(screen.queryByText(/can.t be played in your browser/)).toBeNull();
    });

    it('hides the previous photo behind a spinner until the stepped-to photo has loaded', () => {
        const { rerender, container } = render(<PublicPhotoViewer photos={photos} index={0} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        const spinner = () => container.ownerDocument.querySelector('.pt-viewer-loading');
        const img = () => screen.getByAltText(/\.jpg$/) as HTMLImageElement;
        expect(spinner()).not.toBeNull();
        fireEvent.load(img());
        expect(spinner()).toBeNull();
        expect(img().style.visibility).not.toBe('hidden');

        rerender(<PublicPhotoViewer photos={photos} index={1} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        expect(img().getAttribute('src')).toBe('https://x/b-preview.jpg');
        expect(img().style.visibility).toBe('hidden');
        expect(spinner()).not.toBeNull();
        fireEvent.load(img());
        expect(img().style.visibility).not.toBe('hidden');
        expect(spinner()).toBeNull();

        // Full resolution keeps the same photo, so the preview stays up while it loads.
        rerender(<PublicPhotoViewer photos={photos} index={0} onClose={vi.fn()} onIndexChange={vi.fn()} />);
        fireEvent.load(img());
        fireEvent.click(screen.getByLabelText('Full resolution'));
        expect(img().style.visibility).not.toBe('hidden');
        expect(spinner()).toBeNull();
    });
});
