import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { useState } from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import ViewerShell, { liveCorner, TOOLS_HIDE_MS, type ViewerShellProps } from './ViewerShell';
import { PAGE_GAP_PX, SLIDE_MS } from './swipeNavigate';

const props = (overrides: Partial<ViewerShellProps> = {}): ViewerShellProps => ({
    photoKey: 'IMG_1.HEIC', filename: 'IMG_1.HEIC', title: 'IMG_1.HEIC', index: 0, count: 2,
    onClose: vi.fn(), onStep: vi.fn(), media: { url: 'https://x/preview.jpg', loading: false, progress: 0 },
    fullRes: false, onToggleFullRes: vi.fn(), showFullResControl: true, onDownloadOriginal: vi.fn(), bar: null,
    ...overrides,
});

describe('ViewerShell Live Photos', () => {
    it('plays the motion clip over the still once, then returns to the still', () => {
        render(<ViewerShell {...props({ liveSrc: 'https://x/IMG_1.MOV' })} />);
        expect(document.querySelector('video')).toBeNull();
        fireEvent.click(screen.getByRole('button', { name: 'Play Live Photo' }));
        const clip = document.querySelector('video');
        expect(clip?.getAttribute('src')).toBe('https://x/IMG_1.MOV');
        expect(screen.getByAltText('IMG_1.HEIC')).toBeTruthy();
        fireEvent.ended(clip!);
        expect(document.querySelector('video')).toBeNull();
    });

    it('stops when the viewer moves to another photo', () => {
        const { rerender } = render(<ViewerShell {...props({ liveSrc: 'https://x/IMG_1.MOV' })} />);
        fireEvent.click(screen.getByRole('button', { name: 'Play Live Photo' }));
        rerender(<ViewerShell {...props({ photoKey: 'IMG_2.HEIC', filename: 'IMG_2.HEIC', liveSrc: 'https://x/IMG_2.MOV' })} />);
        expect(document.querySelector('video')).toBeNull();
    });

    it('offers no LIVE control for an ordinary photo or a video', () => {
        const { rerender } = render(<ViewerShell {...props()} />);
        expect(screen.queryByRole('button', { name: 'Play Live Photo' })).toBeNull();
        rerender(<ViewerShell {...props({ liveSrc: 'https://x/IMG_1.MOV', videoSrc: 'https://x/trip.mov' })} />);
        expect(screen.queryByRole('button', { name: 'Play Live Photo' })).toBeNull();
    });
});

describe('ViewerShell video rotation', () => {
    const video = (overrides: Partial<ViewerShellProps> = {}) => props({
        photoKey: 'clip.mp4', filename: 'clip.mp4', title: 'clip.mp4', videoSrc: 'https://x/clip.mp4',
        videoPoster: 'https://x/clip-thumb.jpg', showFullResControl: false, ...overrides,
    });

    it('offers rotate (not zoom) for a video and keeps the native player while upright', () => {
        render(<ViewerShell {...video()} />);
        expect(screen.getByRole('toolbar', { name: 'Video controls' })).toBeTruthy();
        expect(screen.queryByRole('button', { name: 'Zoom in' })).toBeNull();
        expect(document.querySelector('video')?.hasAttribute('controls')).toBe(true);
        expect(screen.queryByRole('group', { name: 'Video playback' })).toBeNull();
    });

    it('turns the picture, swaps in upright controls, and reports the rotation to save', () => {
        const onRotate = vi.fn();
        render(<ViewerShell {...video({ onRotate })} />);
        fireEvent.click(screen.getByRole('button', { name: 'Rotate right' }));
        const el = document.querySelector('video')!;
        expect(el.style.transform).toBe('rotate(90deg)');
        expect(el.hasAttribute('controls')).toBe(false);
        expect(screen.getByRole('group', { name: 'Video playback' })).toBeTruthy();
        expect(screen.getByRole('button', { name: 'Play video' })).toBeTruthy();
        expect(onRotate).toHaveBeenCalledWith(90, 0);
    });

    it('opens a video at its saved rotation', () => {
        render(<ViewerShell {...video({ initialRotation: 270 })} />);
        expect(document.querySelector('video')!.style.transform).toBe('rotate(270deg)');
    });
});

describe('liveCorner', () => {
    it('puts the LIVE button on the drawn photo, not the stage', () => {
        // A 3:4 portrait still in a wide stage is centred with side margins.
        expect(liveCorner({ w: 1536, h: 2048 }, { w: 861, h: 538 }, 0)).toEqual({ left: 239, top: 10 });
        expect(liveCorner({ w: 1536, h: 2048 }, { w: 861, h: 538 }, 90)).toEqual({ left: 172, top: 77 });
        expect(liveCorner(null, { w: 861, h: 538 }, 0)).toBeUndefined();
    });
});

describe('ViewerShell wheel zoom', () => {
    const scale = () => Number(/scale\(([\d.]+)\)/.exec(screen.getByAltText('IMG_1.HEIC').getAttribute('style') || '')?.[1]);

    it('zooms in and back out with a plain mouse wheel over the photo', () => {
        render(<ViewerShell {...props()} />);
        const stage = document.querySelector('.pt-viewer-stage-wrap')!;
        fireEvent.wheel(stage, { deltaY: -100, clientX: 400, clientY: 300 });
        fireEvent.wheel(stage, { deltaY: -100, clientX: 400, clientY: 300 });
        expect(scale()).toBeGreaterThan(1.5);
        for (let i = 0; i < 10; i += 1) fireEvent.wheel(stage, { deltaY: 100, clientX: 400, clientY: 300 });
        expect(scale()).toBe(1);
    });
});

const toolsShown = () => document.querySelector('.pt-viewer')!.classList.contains('tools-visible');
const touch = (el: Element, type: 'touchStart' | 'touchMove' | 'touchEnd', x: number, y: number) => {
    const point = [{ clientX: x, clientY: y }];
    fireEvent[type](el, type === 'touchEnd' ? { touches: [], changedTouches: point } : { touches: point, changedTouches: point });
};
const tapAt = (el: Element, x = 400, y = 300) => { touch(el, 'touchStart', x, y); touch(el, 'touchEnd', x, y); };
const zoomIn = () => {
    const stage = document.querySelector('.pt-viewer-stage-wrap')!;
    fireEvent.wheel(stage, { deltaY: -100, clientX: 400, clientY: 300 });
    fireEvent.wheel(stage, { deltaY: -100, clientX: 400, clientY: 300 });
};

describe('ViewerShell info panel dismissal', () => {
    it('a click on the photo closes the open info panel and leaves the floating tools alone', () => {
        const onDismissInfo = vi.fn();
        render(<ViewerShell {...props({ onDismissInfo })} />);
        fireEvent.click(screen.getByAltText('IMG_1.HEIC'));
        expect(onDismissInfo).toHaveBeenCalledTimes(1);
        expect(toolsShown()).toBe(false);
    });

    it('a mouse click closes it too', () => {
        const onDismissInfo = vi.fn();
        render(<ViewerShell {...props({ onDismissInfo })} />);
        const photo = document.querySelector('.pt-viewer-photo')!;
        fireEvent.pointerDown(photo, { pointerType: 'mouse' });
        fireEvent.click(screen.getByAltText('IMG_1.HEIC'));
        expect(onDismissInfo).toHaveBeenCalledTimes(1);
        expect(toolsShown()).toBe(false);
    });

    it('a tap on a video closes it', () => {
        const onDismissInfo = vi.fn();
        render(<ViewerShell {...props({ photoKey: 'clip.mp4', filename: 'clip.mp4', videoSrc: 'https://x/clip.mp4', showFullResControl: false, onDismissInfo })} />);
        fireEvent.click(document.querySelector('video')!);
        expect(onDismissInfo).toHaveBeenCalledTimes(1);
        expect(toolsShown()).toBe(false);
    });

    it('a tap on a zoomed photo closes it instead of toggling the tools', () => {
        const onDismissInfo = vi.fn();
        render(<ViewerShell {...props({ onDismissInfo })} />);
        zoomIn();
        tapAt(document.querySelector('.pt-viewer-photo')!);
        expect(onDismissInfo).toHaveBeenCalledTimes(1);
        expect(toolsShown()).toBe(false);
    });

    it('a click on the info panel itself does not close it', () => {
        const onDismissInfo = vi.fn();
        render(<ViewerShell {...props({ onDismissInfo, info: <aside className="pt-viewer-info">Details</aside> })} />);
        fireEvent.click(screen.getByText('Details'));
        expect(onDismissInfo).not.toHaveBeenCalled();
    });

    it('with no info panel open a click toggles the tools as before', () => {
        render(<ViewerShell {...props()} />);
        fireEvent.click(screen.getByAltText('IMG_1.HEIC'));
        expect(toolsShown()).toBe(true);
    });
});

describe('ViewerShell floating panel', () => {
    afterEach(() => { vi.useRealTimers(); });

    it('a tap shows it, and it hides itself after a few seconds', () => {
        vi.useFakeTimers();
        render(<ViewerShell {...props()} />);
        expect(toolsShown()).toBe(false);
        fireEvent.click(screen.getByAltText('IMG_1.HEIC'));
        expect(toolsShown()).toBe(true);
        act(() => { vi.advanceTimersByTime(TOOLS_HIDE_MS - 100); });
        expect(toolsShown()).toBe(true);
        act(() => { vi.advanceTimersByTime(200); });
        expect(toolsShown()).toBe(false);
    });

    it('using it keeps it up', () => {
        vi.useFakeTimers();
        render(<ViewerShell {...props()} />);
        fireEvent.click(screen.getByAltText('IMG_1.HEIC'));
        act(() => { vi.advanceTimersByTime(TOOLS_HIDE_MS - 500); });
        vi.setSystemTime(Date.now() + 1000);
        fireEvent.pointerDown(screen.getByRole('toolbar', { name: 'Image controls' }));
        act(() => { vi.advanceTimersByTime(TOOLS_HIDE_MS - 500); });
        expect(toolsShown()).toBe(true);
    });

    it('stays up while a full-resolution download shows its progress', () => {
        vi.useFakeTimers();
        render(<ViewerShell {...props({ fullRes: true, media: { url: 'https://x/preview.jpg', loading: true, progress: 40 } })} />);
        fireEvent.click(screen.getByAltText('IMG_1.HEIC'));
        act(() => { vi.advanceTimersByTime(TOOLS_HIDE_MS * 3); });
        expect(toolsShown()).toBe(true);
    });

    it('a tap on a video shows the same panel, with rotate', () => {
        render(<ViewerShell {...props({ photoKey: 'clip.mp4', filename: 'clip.mp4', videoSrc: 'https://x/clip.mp4', showFullResControl: false })} />);
        expect(toolsShown()).toBe(false);
        fireEvent.click(document.querySelector('video')!);
        expect(toolsShown()).toBe(true);
        expect(screen.getByRole('button', { name: 'Rotate left' })).toBeTruthy();
        fireEvent.click(document.querySelector('video')!);
        expect(toolsShown()).toBe(false);
    });

    it('a tap still toggles it while zoomed in, and a double tap zooms back out', () => {
        render(<ViewerShell {...props()} />);
        zoomIn();
        const photo = document.querySelector('.pt-viewer-photo')!;
        expect(screen.getByAltText('IMG_1.HEIC').getAttribute('style')).toContain('scale(1.');
        tapAt(photo);
        expect(toolsShown()).toBe(true);
        tapAt(photo);
        expect(screen.getByAltText('IMG_1.HEIC').getAttribute('style')).toContain('scale(1)');
    });

    it('its buttons still work while zoomed in', () => {
        render(<ViewerShell {...props()} />);
        zoomIn();
        const zoomOut = screen.getByRole('button', { name: 'Zoom out' });
        const start = new TouchEvent('touchstart', { bubbles: true, cancelable: true });
        Object.defineProperty(start, 'touches', { value: [{ clientX: 10, clientY: 10 }] });
        zoomOut.dispatchEvent(start);
        expect(start.defaultPrevented).toBe(false);
    });

    it('wheel zoom leaves a video alone, so a swipe still steps past it', async () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ photoKey: 'clip.mp4', filename: 'clip.mp4', videoSrc: 'https://x/clip.mp4', showFullResControl: false, onStep })} />);
        zoomIn();
        const stage = document.querySelector('.pt-viewer-stage')!;
        touch(stage, 'touchStart', 300, 300);
        touch(stage, 'touchEnd', 150, 300);
        await act(async () => { await new Promise((r) => setTimeout(r, SLIDE_MS + 80)); });
        expect(onStep).toHaveBeenCalledWith(1);
    });
});

describe('ViewerShell swipe down to close', () => {
    it('closes on a swipe down the photo', () => {
        const onClose = vi.fn();
        render(<ViewerShell {...props({ onClose })} />);
        const stage = document.querySelector('.pt-viewer-stage')!;
        touch(stage, 'touchStart', 200, 100);
        touch(stage, 'touchMove', 205, 180);
        expect((stage as HTMLElement).style.transform).toContain('translateY(80px)');
        touch(stage, 'touchEnd', 205, 260);
        expect(onClose).toHaveBeenCalledTimes(1);
        expect((stage as HTMLElement).style.transform).toBe('');
    });

    it('springs back from a short or sideways drag', async () => {
        const onClose = vi.fn();
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onClose, onStep })} />);
        const stage = document.querySelector('.pt-viewer-stage')!;
        touch(stage, 'touchStart', 200, 100);
        touch(stage, 'touchEnd', 200, 150);
        touch(stage, 'touchStart', 300, 100);
        touch(stage, 'touchEnd', 150, 160);
        await act(async () => { await new Promise((r) => setTimeout(r, SLIDE_MS + 80)); });
        expect(onClose).not.toHaveBeenCalled();
        expect(onStep).toHaveBeenCalledWith(1);
    });

    it('does not close while zoomed in, where one finger pans', () => {
        const onClose = vi.fn();
        render(<ViewerShell {...props({ onClose })} />);
        zoomIn();
        const stage = document.querySelector('.pt-viewer-stage')!;
        touch(stage, 'touchStart', 200, 100);
        touch(stage, 'touchEnd', 200, 400);
        expect(onClose).not.toHaveBeenCalled();
    });
});

describe('ViewerShell full resolution', () => {
    it('hands back to the caller when the browser cannot draw the original', () => {
        const onFullResFailed = vi.fn();
        render(<ViewerShell {...props({ fullRes: true, media: { url: 'blob:original', loading: false, progress: 100 }, onFullResFailed })} />);
        fireEvent.error(screen.getByAltText('IMG_1.HEIC'));
        expect(onFullResFailed).toHaveBeenCalledTimes(1);
        expect(screen.queryByText(/Unsupported format/)).toBeNull();
    });

    it('still reports an undrawable preview as unsupported', () => {
        render(<ViewerShell {...props({ onFullResFailed: vi.fn() })} />);
        fireEvent.error(screen.getByAltText('IMG_1.HEIC'));
        expect(screen.getByText(/Unsupported format/)).toBeTruthy();
    });
});

describe('ViewerShell swipe up from the bottom', () => {
    const swipe = (target: Element, from: number, to: number, ts = [0, 200]) => {
        fireEvent.touchStart(target, { touches: [{ clientX: 100, clientY: from }], timeStamp: ts[0] });
        fireEvent.touchEnd(target, { changedTouches: [{ clientX: 100, clientY: to }], timeStamp: ts[1] });
    };
    const dialog = () => screen.getByRole('dialog');

    it('opens from the bottom zone', () => {
        const open = vi.fn();
        render(<ViewerShell {...props({ onSwipeUpFromBottom: open })} />);
        swipe(dialog(), window.innerHeight - 70, window.innerHeight - 200);
        expect(open).toHaveBeenCalledTimes(1);
    });

    it('ignores swipes from the home-indicator strip, higher up, or on a button', () => {
        const open = vi.fn();
        render(<ViewerShell {...props({ onSwipeUpFromBottom: open })} />);
        swipe(dialog(), window.innerHeight - 5, window.innerHeight - 200);
        swipe(dialog(), window.innerHeight - 400, window.innerHeight - 600);
        swipe(screen.getByRole('button', { name: 'Previous' }), window.innerHeight - 70, window.innerHeight - 200);
        expect(open).not.toHaveBeenCalled();
    });
});

describe('ViewerShell swipe down closes the info panel', () => {
    const withPanel = (close = vi.fn(), onClose = vi.fn()) => {
        render(<ViewerShell {...props({ onClose, onDismissInfo: close, info: <aside className="pt-viewer-info"><p>Details</p></aside> })} />);
        return { close, onClose, panel: screen.getByText('Details') };
    };
    const drag = (target: Element, from: number, to: number) => {
        fireEvent.touchStart(target, { touches: [{ clientX: 100, clientY: from }] });
        fireEvent.touchEnd(target, { changedTouches: [{ clientX: 100, clientY: to }] });
    };

    it('closes on a downward swipe over the panel', () => {
        const { close, onClose, panel } = withPanel();
        drag(panel, 300, 420);
        expect(close).toHaveBeenCalledTimes(1);
        expect(onClose).not.toHaveBeenCalled();
    });

    it('ignores short drags and upward swipes', () => {
        const { close, panel } = withPanel();
        drag(panel, 300, 330);
        drag(panel, 300, 200);
        expect(close).not.toHaveBeenCalled();
    });

    it('closes only the panel, not the viewer, when swiping down on the photo', () => {
        const { close, onClose } = withPanel();
        drag(document.querySelector('.pt-viewer-stage')!, 200, 400);
        expect(close).toHaveBeenCalledTimes(1);
        expect(onClose).not.toHaveBeenCalled();
    });
});

describe('ViewerShell double-tap like', () => {
    it('likes on two quick clicks, shows a heart, and does not zoom', () => {
        const onDoubleTapLike = vi.fn();
        render(<ViewerShell {...props({ onDoubleTapLike })} />);
        const photo = document.querySelector('.pt-viewer-photo')!;
        fireEvent.click(photo, { clientX: 100, clientY: 100 });
        expect(onDoubleTapLike).not.toHaveBeenCalled();
        fireEvent.click(photo, { clientX: 102, clientY: 101 });
        fireEvent.doubleClick(photo, { clientX: 102, clientY: 101 });
        expect(onDoubleTapLike).toHaveBeenCalledTimes(1);
        expect(document.querySelector('.pt-viewer-heart')).not.toBeNull();
        expect((document.querySelector('.pt-viewer-heart') as HTMLElement).style.left).toBe('102px');
        expect(document.querySelector('.pt-viewer-zoom-label')?.textContent).toBe('100%');
    });

    it('still zooms on double-click when no like handler is given', () => {
        render(<ViewerShell {...props()} />);
        const photo = document.querySelector('.pt-viewer-photo')!;
        fireEvent.doubleClick(photo, { clientX: 100, clientY: 100 });
        expect(document.querySelector('.pt-viewer-heart')).toBeNull();
    });
});

describe('ViewerShell swipe between photos', () => {
    const slide = () => document.querySelector<HTMLElement>('.pt-viewer-photo')!;
    const stageEl = () => document.querySelector('.pt-viewer-stage')!;
    const reduceMotion = (on: boolean) => {
        window.matchMedia = ((q: string) => ({ matches: on && q.includes('reduce'), media: q, addEventListener: () => {}, removeEventListener: () => {} })) as unknown as typeof window.matchMedia;
    };
    afterEach(() => { vi.useRealTimers(); reduceMotion(false); });

    it('moves the photo with the finger, and springs back from a short drag', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ index: 1, count: 3, onStep })} />);
        touch(stageEl(), 'touchStart', 200, 300);
        touch(stageEl(), 'touchMove', 170, 302);
        expect(slide().style.transform).toBe('translateX(-30px)');
        touch(stageEl(), 'touchEnd', 190, 300);
        expect(slide().style.transform).toBe('');
        expect(onStep).not.toHaveBeenCalled();
    });

    it('slides the photo out, steps, then slides the next one in from the other side', () => {
        vi.useFakeTimers();
        const onStep = vi.fn();
        const { rerender } = render(<ViewerShell {...props({ index: 1, count: 3, onStep })} />);
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchMove', 150, 300);
        touch(stageEl(), 'touchEnd', 100, 300);
        expect(onStep).not.toHaveBeenCalled();
        expect(slide().style.transform).toMatch(/translateX\(-\d+px\)/);
        act(() => { vi.advanceTimersByTime(SLIDE_MS + 30); });
        expect(onStep).toHaveBeenCalledWith(1);
        rerender(<ViewerShell {...props({ index: 2, count: 3, photoKey: 'IMG_2.HEIC', filename: 'IMG_2.HEIC', onStep })} />);
        expect(slide().style.transform).toBe('');
        expect(slide().style.transition).toContain('transform');
    });

    it('brings the photo back if the step goes nowhere', () => {
        vi.useFakeTimers();
        render(<ViewerShell {...props({ index: 1, count: 3 })} />);
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchEnd', 100, 300);
        act(() => { vi.advanceTimersByTime(SLIDE_MS + 300); });
        expect(slide().style.transform).toBe('');
    });

    it('resists and never steps past the first or last photo', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ index: 0, count: 2, onStep })} />);
        touch(stageEl(), 'touchStart', 100, 300);
        touch(stageEl(), 'touchMove', 200, 300);
        expect(slide().style.transform).toBe('translateX(30px)');
        touch(stageEl(), 'touchEnd', 350, 300);
        expect(onStep).not.toHaveBeenCalled();
        expect(slide().style.transform).toBe('');
    });

    it('does not slide while zoomed in', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        zoomIn();
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchMove', 150, 300);
        expect(slide().style.transform).toBe('');
        touch(stageEl(), 'touchEnd', 100, 300);
        expect(onStep).not.toHaveBeenCalled();
    });

    it('under prefers-reduced-motion still follows the finger and shows the neighbour, but never animates', () => {
        reduceMotion(true);
        const onStep = vi.fn();
        render(<ViewerShell {...props({ index: 1, count: 3, onStep, peek: { prev: { src: 'https://x/p.jpg' }, next: { src: 'https://x/n.jpg' } } })} />);
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchMove', 200, 300);
        expect(slide().style.transform).toBe('translateX(-100px)');
        expect(slide().style.transition).toBe('none');
        expect(document.querySelector<HTMLElement>('.pt-viewer-peek.next')!.style.transform).toBe(`translateX(${-100 + window.innerWidth + PAGE_GAP_PX}px)`);
        touch(stageEl(), 'touchEnd', 100, 300);
        expect(onStep).toHaveBeenCalledWith(1); // at once, no slide-out timer
        expect(slide().style.transform).toBe('');
    });

    it('under prefers-reduced-motion the next photo fades in (Web Animations) instead of cutting', () => {
        reduceMotion(true);
        const animate = vi.fn();
        (HTMLElement.prototype as unknown as { animate: unknown }).animate = animate;
        try {
            const onStep = vi.fn();
            const { rerender } = render(<ViewerShell {...props({ index: 1, count: 3, onStep })} />);
            touch(stageEl(), 'touchStart', 300, 300);
            touch(stageEl(), 'touchEnd', 100, 300);
            expect(animate).not.toHaveBeenCalled();
            rerender(<ViewerShell {...props({ index: 2, count: 3, photoKey: 'IMG_2.HEIC', filename: 'IMG_2.HEIC', onStep })} />);
            expect(animate).toHaveBeenCalledTimes(1);
            expect(animate.mock.calls[0][0]).toEqual([{ opacity: 0 }, { opacity: 1 }]);
            expect(slide().style.transition).toBe('none');
        } finally {
            delete (HTMLElement.prototype as unknown as { animate?: unknown }).animate;
        }
    });

    it('never drops a swipe made while the last one is still sliding: each lands on its own photo', () => {
        vi.useFakeTimers();
        const seen: number[] = [];
        const Harness = () => {
            const [i, setI] = useState(2);
            return (
                <>
                    <ViewerShell {...props({
                        index: i, count: 10, photoKey: `P${i}`, filename: `P${i}.jpg`, title: `P${i}`,
                        onStep: (d) => { seen.push(d); setI((n) => Math.min(9, Math.max(0, n + d))); },
                    })} />
                    <output data-testid="at">{i}</output>
                </>
            );
        };
        render(<Harness />);
        const swipe = (from: number, to: number) => { touch(stageEl(), 'touchStart', from, 300); touch(stageEl(), 'touchMove', (from + to) / 2, 300); touch(stageEl(), 'touchEnd', to, 300); };
        // Three left swipes and a right one, each begun well inside the previous one's slide.
        swipe(300, 100);
        act(() => { vi.advanceTimersByTime(60); });
        swipe(300, 100);
        act(() => { vi.advanceTimersByTime(60); });
        swipe(300, 100);
        act(() => { vi.advanceTimersByTime(60); });
        swipe(100, 300);
        act(() => { vi.advanceTimersByTime(SLIDE_MS * 3); });
        expect(seen).toEqual([1, 1, 1, -1]);
        expect(screen.getByTestId('at').textContent).toBe('4'); // 2 + 1 + 1 + 1 - 1
    });

    it('draws the neighbours beside the photo while dragging, and keeps the one swiped in until the photo loads', async () => {
        const peek = { prev: { src: 'https://x/prev.jpg' }, next: { src: 'https://x/next.jpg' } };
        const { rerender } = render(<ViewerShell {...props({ index: 1, count: 3, peek })} />);
        const peekEl = (side: string) => document.querySelector<HTMLElement>(`.pt-viewer-peek.${side}`)!;
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchMove', 250, 300);
        // jsdom has no layout, so the stage falls back to the window width.
        expect(peekEl('next').style.transform).toBe(`translateX(${-50 + window.innerWidth + PAGE_GAP_PX}px)`);
        expect(peekEl('prev').style.transform).toBe(`translateX(${-50 - window.innerWidth - PAGE_GAP_PX}px)`);
        touch(stageEl(), 'touchEnd', 100, 300);
        await act(async () => { await new Promise((r) => setTimeout(r, SLIDE_MS + 80)); });
        rerender(<ViewerShell {...props({ index: 2, count: 3, photoKey: 'IMG_2.HEIC', filename: 'IMG_2.HEIC', peek: { prev: { src: 'https://x/1.jpg' }, next: null } })} />);
        expect(document.querySelector('.pt-viewer-peek.held img')?.getAttribute('src')).toBe('https://x/next.jpg');
        fireEvent.load(screen.getByAltText('IMG_2.HEIC'));
        expect(document.querySelector('.pt-viewer-peek.held')).toBeNull();
    });

    it('slides a blank tile in for a neighbour whose thumbnail is not ready, instead of a gap', () => {
        render(<ViewerShell {...props({ index: 1, count: 3, peek: { prev: null, next: { src: 'https://x/next.jpg' } } })} />);
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchMove', 250, 300);
        const prev = document.querySelector<HTMLElement>('.pt-viewer-peek.prev')!;
        expect(prev.querySelector('.pt-viewer-peek-blank')).not.toBeNull();
        expect(prev.style.transform).toBe(`translateX(${-50 - window.innerWidth - PAGE_GAP_PX}px)`);
    });

    it('holds the blank tile after a swipe to a photo with no thumbnail, so there is no black flash', async () => {
        const { rerender } = render(<ViewerShell {...props({ index: 1, count: 3, peek: { prev: { src: 'https://x/p.jpg' }, next: null } })} />);
        touch(stageEl(), 'touchStart', 300, 300);
        touch(stageEl(), 'touchMove', 200, 300);
        touch(stageEl(), 'touchEnd', 100, 300);
        await act(async () => { await new Promise((r) => setTimeout(r, SLIDE_MS + 80)); });
        rerender(<ViewerShell {...props({ index: 2, count: 3, photoKey: 'IMG_2.HEIC', filename: 'IMG_2.HEIC', peek: { prev: { src: 'https://x/1.jpg' }, next: null } })} />);
        const held = document.querySelector<HTMLElement>('.pt-viewer-peek.held');
        expect(held?.querySelector('.pt-viewer-peek-blank')).not.toBeNull();
        expect(slide().style.transform).toBe(''); // not re-sliding in from the side
        expect(slide().style.transition).toBe('none');
        fireEvent.load(screen.getByAltText('IMG_2.HEIC'));
        expect(document.querySelector('.pt-viewer-peek.held')).toBeNull();
    });

    it('has no tile past the first or last photo', () => {
        render(<ViewerShell {...props({ index: 0, count: 2, peek: { prev: null, next: null } })} />);
        expect(document.querySelector('.pt-viewer-peek.prev')).toBeNull();
        expect(document.querySelector('.pt-viewer-peek.next')).not.toBeNull();
    });
});

describe('ViewerShell swipe onto a video', () => {
    const peek = { prev: null, next: { src: 'https://x/next.jpg' } };
    const swipeLeft = () => {
        const stage = document.querySelector('.pt-viewer-stage')!;
        touch(stage, 'touchStart', 300, 300);
        touch(stage, 'touchMove', 100, 300);
        touch(stage, 'touchEnd', 100, 300);
    };
    const arrive = (videoSrc: string) => {
        vi.useFakeTimers();
        const { rerender } = render(<ViewerShell {...props({ index: 1, count: 3, peek })} />);
        swipeLeft();
        act(() => { vi.advanceTimersByTime(SLIDE_MS); });
        rerender(<ViewerShell {...props({ index: 2, count: 3, photoKey: 'clip.mp4', filename: 'clip.mp4', videoSrc, media: { url: undefined, loading: false, progress: 0 }, peek })} />);
        vi.useRealTimers();
    };

    const frames = () => act(async () => { await new Promise((r) => setTimeout(r, 60)); });

    it('keeps the dragged-in thumbnail until the video has a frame to show', async () => {
        arrive('https://x/clip.mp4');
        const video = document.querySelector('video')!;
        fireEvent.loadedMetadata(video);
        await frames();
        expect(document.querySelector('.pt-viewer-peek.held')).not.toBeNull();
        fireEvent.loadedData(video);
        await frames();
        expect(document.querySelector('.pt-viewer-peek.held')).toBeNull();
    });

    it('asks for the first frame, so a video with no poster is not a black box', () => {
        arrive('https://x/clip.mp4');
        expect(document.querySelector('video')!.getAttribute('src')).toBe('https://x/clip.mp4#t=0.001');
    });
});

describe('ViewerShell double-tap heart feedback', () => {
    const tapTwice = (photo: Element) => {
        fireEvent.click(photo, { clientX: 100, clientY: 100 });
        fireEvent.click(photo, { clientX: 101, clientY: 100 });
    };

    it('answers a like with a whole heart at the tap point', () => {
        render(<ViewerShell {...props({ onDoubleTapLike: () => true })} />);
        tapTwice(document.querySelector('.pt-viewer-photo')!);
        const heart = screen.getByTestId('viewer-heart');
        expect(heart.className).not.toContain('broken');
        expect(heart.style.left).toBe('101px');
        expect(heart.style.top).toBe('100px');
    });

    it('answers an un-like with a broken heart instead of nothing', () => {
        render(<ViewerShell {...props({ onDoubleTapLike: () => false })} />);
        tapTwice(document.querySelector('.pt-viewer-photo')!);
        const heart = screen.getByTestId('viewer-heart');
        expect(heart.className).toContain('broken');
        expect(heart.querySelectorAll('.half').length).toBe(2);
    });

    it('draws it large, solid white and with a shadow so it reads on any photo (it was 28px at 38% white)', () => {
        const css = readFileSync(`${__dirname}/../prototype.css`, 'utf8');
        const rule = (sel: string) => css.split('\n').find((l) => l.startsWith(sel)) ?? '';
        const box = rule('.pt-viewer-heart {');
        const min = Number(/width: clamp\((\d+)px/.exec(box)?.[1]);
        expect(min).toBeGreaterThanOrEqual(80);
        const svg = rule('.pt-viewer-heart svg {');
        expect(svg).toMatch(/fill: #fff;/);
        expect(svg).toContain('drop-shadow');
    });

    it('stays visible under Reduce Motion: a fade that survives the global 0.001ms animation override', () => {
        const css = readFileSync(`${__dirname}/../prototype.css`, 'utf8');
        const global = readFileSync(`${__dirname}/../../../index.css`, 'utf8');
        // The global rule that squashes every animation to ~0 (which would skip the heart to its hidden end state)...
        expect(global).toMatch(/prefers-reduced-motion: reduce\) \{\s*\*,[\s\S]*?animation-duration: 0\.001ms !important/);
        // ...so the heart must win back its duration with !important, and never be hidden or disabled itself.
        const block = /@media \(prefers-reduced-motion: reduce\) \{\s*\.pt-viewer \.pt-viewer-heart \{([^}]*)\}/.exec(css)?.[1] ?? '';
        expect(block).toMatch(/animation: pt-heart-fade 0\.9s linear forwards !important/);
        expect(block).not.toMatch(/display: none|animation: none/);
        const fade = /@keyframes pt-heart-fade \{([^\n]*)\}/.exec(css)?.[1] ?? '';
        expect(fade).toContain('opacity: 1');
        expect(fade).not.toMatch(/scale|translate\(-50%, calc/);
    });
});
