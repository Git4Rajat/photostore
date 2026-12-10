import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import ViewerShell, { type ViewerShellProps } from './ViewerShell';
import { FILM_TUCK_MS, centredIndex, visibleRange, type ViewerStrip } from './ViewerFilmstrip';

const media = (opts: { phone?: boolean; reduce?: boolean }) => {
    window.matchMedia = ((q: string) => ({
        matches: (opts.phone && q.includes('max-width')) || (opts.reduce && q.includes('reduce')) || false,
        media: q, addEventListener: () => {}, removeEventListener: () => {},
    })) as unknown as typeof window.matchMedia;
};

const strip = (overrides: Partial<ViewerStrip> = {}): ViewerStrip => ({
    thumb: (i) => ({ src: `https://x/t${i}.jpg` }),
    label: (i) => (i < 100 ? 'October 2024' : 'August 2024'),
    ...overrides,
});

const props = (overrides: Partial<ViewerShellProps> = {}): ViewerShellProps => ({
    photoKey: 'p500', filename: 'p500.jpg', title: 'p500.jpg', index: 500, count: 30000, strip: strip(),
    onClose: vi.fn(), onStep: vi.fn(), media: { url: 'https://x/preview.jpg', loading: false, progress: 0 },
    fullRes: false, onToggleFullRes: vi.fn(), showFullResControl: false, onDownloadOriginal: vi.fn(), bar: null,
    ...overrides,
});

const film = () => document.querySelector<HTMLElement>('.pt-viewer-film')!;
const scroller = () => document.querySelector<HTMLElement>('.pt-film-scroll')!;
const tiles = () => document.querySelectorAll('.pt-film-tile');

afterEach(() => { cleanup(); vi.useRealTimers(); media({}); });

describe('filmstrip positions', () => {
    it('draws only the tiles near the screen, however big the library', () => {
        render(<ViewerShell {...props()} />);
        expect(tiles().length).toBeGreaterThan(5);
        expect(tiles().length).toBeLessThan(60);
        expect(film().querySelector('.pt-film-track')?.getAttribute('style')).toContain('width');
    });

    it('computes the visible window and the centred position', () => {
        expect(visibleRange(0, 400, 56, 10, 0)).toEqual([0, 7]);
        expect(visibleRange(56 * 1000, 400, 56, 30000, 2)[0]).toBe(997);
        expect(centredIndex(24 + 56 * 20 - 200 + 28, 400, 56, 100)).toBe(20);
        expect(centredIndex(0, 400, 56, 3)).toBe(2);
    });

    it('centres the current photo with a ring, and follows when the photo steps', () => {
        const { rerender } = render(<ViewerShell {...props()} />);
        expect(document.querySelector('.pt-film-tile.cur')?.getAttribute('aria-label')).toBe('Photo 501 of 30000');
        const before = scroller().scrollLeft;
        media({ reduce: true });
        rerender(<ViewerShell {...props({ index: 501, photoKey: 'p501' })} />);
        expect(scroller().scrollLeft).toBe(before + 56);
        expect(document.querySelector('.pt-film-tile.cur')?.getAttribute('aria-label')).toContain('Photo 502');
    });

    it('shows the month and "N of total" above the strip on desktop, and follows the scroll, not the photo', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ index: 500, onStep })} />);
        expect(document.querySelector('.pt-film-pos b')?.textContent).toBe('August 2024');
        scroller().scrollLeft = 24 + 56 * 20; // far back
        fireEvent.scroll(scroller());
        expect(document.querySelector('.pt-film-pos b')?.textContent).toBe('October 2024');
        expect(document.querySelector('.pt-film-pos span')?.textContent).toMatch(/^\d+ of 30,?000$/);
        expect(onStep).not.toHaveBeenCalled();
    });

    it('reports the window near the screen so thumbnails can be fetched', () => {
        const onWindow = vi.fn();
        render(<ViewerShell {...props({ strip: strip({ onWindow }) })} />);
        const [start, end] = onWindow.mock.calls[onWindow.mock.calls.length - 1];
        expect(start).toBeLessThanOrEqual(500);
        expect(end).toBeGreaterThan(500);
        expect(end - start).toBeLessThan(80);
    });

    it('opens the tapped photo by stepping the distance to it', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        fireEvent.click(screen.getByLabelText('Photo 505 of 30000') as Element);
        expect(onStep).toHaveBeenCalledWith(4);
    });

    it('has no strip for one photo or when none is given', () => {
        const { rerender } = render(<ViewerShell {...props({ count: 1, index: 0 })} />);
        expect(film()).toBeNull();
        rerender(<ViewerShell {...props({ strip: undefined })} />);
        expect(film()).toBeNull();
    });
});

describe('filmstrip on a phone', () => {
    const open = () => fireEvent.click(film());
    const state = () => ['tucked', 'open'].find((c) => film().classList.contains(c));

    it('is tucked to a thin line of tiny squares with no thumbnails or header', () => {
        media({ phone: true });
        render(<ViewerShell {...props()} />);
        expect(state()).toBe('tucked');
        expect(film().querySelector('img')).toBeNull();
        expect(film().querySelector('.pt-film-pos')).toBeNull();
        expect((tiles()[0] as HTMLElement).style.width).toBe('12px');
    });

    it('opens on one tap (without opening a photo), then tucks by itself after about 3 s', () => {
        vi.useFakeTimers();
        media({ phone: true });
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        fireEvent.click(tiles()[3]);
        expect(state()).toBe('open');
        expect(onStep).not.toHaveBeenCalled();
        expect(film().querySelector('img')).not.toBeNull();
        expect(film().querySelector('.pt-film-pos')).not.toBeNull();
        expect((tiles()[0] as HTMLElement).style.width).toBe('40px');
        act(() => { vi.advanceTimersByTime(FILM_TUCK_MS - 100); });
        expect(state()).toBe('open');
        act(() => { vi.advanceTimersByTime(200); });
        expect(state()).toBe('tucked');
    });

    it('touching or scrolling restarts the timer', () => {
        vi.useFakeTimers();
        media({ phone: true });
        render(<ViewerShell {...props()} />);
        open();
        act(() => { vi.advanceTimersByTime(2500); });
        fireEvent.touchStart(scroller(), { touches: [{ clientX: 100, clientY: 10 }] });
        act(() => { vi.advanceTimersByTime(1000); }); // the strip's own recentring has settled by now
        fireEvent.scroll(scroller());
        act(() => { vi.advanceTimersByTime(2500); });
        expect(state()).toBe('open');
        act(() => { vi.advanceTimersByTime(600); });
        expect(state()).toBe('tucked');
    });

    it('tucks at once when a photo is picked, and does not reopen from that tap', () => {
        vi.useFakeTimers();
        media({ phone: true });
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        open();
        fireEvent.click(screen.getByLabelText('Photo 503 of 30000'));
        expect(onStep).toHaveBeenCalledWith(2);
        expect(state()).toBe('tucked');
    });

    it('is always out on desktop, with larger tiles', () => {
        render(<ViewerShell {...props()} />);
        expect(film().classList.contains('desktop')).toBe(true);
        expect((tiles()[0] as HTMLElement).style.width).toBe('52px');
    });
});

describe('filmstrip and the photo gestures', () => {
    const t = (el: Element, type: 'touchStart' | 'touchMove' | 'touchEnd', x: number, y: number, ts = 0) => {
        const point = { clientX: x, clientY: y };
        fireEvent[type](el, type === 'touchEnd' ? { changedTouches: [point], timeStamp: ts } : { touches: [point], timeStamp: ts });
    };

    it('a sideways swipe on the strip moves neither the photo nor the photo\'s swipe-to-step', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        const photo = document.querySelector<HTMLElement>('.pt-viewer-photo')!;
        t(scroller(), 'touchStart', 300, 600, 0);
        t(scroller(), 'touchMove', 120, 602, 40);
        t(scroller(), 'touchEnd', 100, 602, 80);
        expect(onStep).not.toHaveBeenCalled();
        expect(photo.style.transform).toBe('');
    });

    it('a swipe up on the strip does not open the info panel, and a swipe down does not close the viewer', () => {
        const open = vi.fn();
        const onClose = vi.fn();
        render(<ViewerShell {...props({ onSwipeUpFromBottom: open, onClose })} />);
        const y = window.innerHeight - 70;
        t(scroller(), 'touchStart', 100, y, 0);
        t(scroller(), 'touchEnd', 100, y - 150, 200);
        t(scroller(), 'touchStart', 100, y - 200, 300);
        t(scroller(), 'touchEnd', 100, y + 40, 500);
        expect(open).not.toHaveBeenCalled();
        expect(onClose).not.toHaveBeenCalled();
    });

    it('a swipe up from the bottom of the photo area still opens the panel', () => {
        const open = vi.fn();
        render(<ViewerShell {...props({ onSwipeUpFromBottom: open })} />);
        const dialog = screen.getByRole('dialog');
        t(dialog, 'touchStart', 100, window.innerHeight - 70, 0);
        t(dialog, 'touchEnd', 100, window.innerHeight - 200, 200);
        expect(open).toHaveBeenCalledTimes(1);
    });

    it('swiping the photo still slides to the neighbour, with the strip showing', () => {
        vi.useFakeTimers();
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        const stage = document.querySelector('.pt-viewer-stage')!;
        t(stage, 'touchStart', 300, 300, 0);
        t(stage, 'touchMove', 120, 301, 40);
        t(stage, 'touchEnd', 100, 301, 80);
        act(() => { vi.advanceTimersByTime(400); });
        expect(onStep).toHaveBeenCalledWith(1);
    });

    it('double-tapping the photo still likes it, and taps on the strip do not count towards it', () => {
        const like = vi.fn();
        render(<ViewerShell {...props({ onDoubleTapLike: like })} />);
        const photo = document.querySelector('.pt-viewer-photo')!;
        fireEvent.click(tiles()[0], { clientX: 100, clientY: 100 });
        fireEvent.click(photo, { clientX: 100, clientY: 100 });
        expect(like).not.toHaveBeenCalled();
        fireEvent.click(photo, { clientX: 101, clientY: 100 });
        expect(like).toHaveBeenCalledTimes(1);
    });

    it('arrow keys still step one photo', () => {
        const onStep = vi.fn();
        render(<ViewerShell {...props({ onStep })} />);
        fireEvent.keyDown(document, { key: 'ArrowRight' });
        fireEvent.keyDown(document, { key: 'ArrowLeft' });
        expect(onStep.mock.calls).toEqual([[1], [-1]]);
    });

    it('a mouse wheel over the strip scrolls it sideways instead of zooming the photo', () => {
        render(<ViewerShell {...props()} />);
        const before = scroller().scrollLeft;
        const wheel = new WheelEvent('wheel', { deltaY: 120, bubbles: true, cancelable: true });
        scroller().dispatchEvent(wheel);
        expect(wheel.defaultPrevented).toBe(true);
        expect(scroller().scrollLeft).toBe(before + 120);
        expect(document.querySelector('.pt-viewer-zoom-label')?.textContent).toBe('100%');
    });
});
