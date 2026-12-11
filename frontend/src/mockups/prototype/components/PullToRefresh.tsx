import React, { useCallback, useEffect, useRef } from 'react';
import { ArrowDown, Loader2 } from 'lucide-react';
import { useStore } from '../store';

/**
 * Pull-to-refresh for .pt-body (the app's one scroll container), with a rubber-band feel.
 *
 * Touch only. Starts when a downward drag begins with .pt-body scrolled to the very top; the
 * content then follows the finger with rising resistance (an elastic stretch, never 1:1) and an
 * arrow turns once the pull passes the threshold. On release past the threshold the content
 * settles at a resting offset showing a spinner while the page's data refetches, then springs
 * back with a small overshoot (the "boomerang"). Released early, it just snaps back.
 *
 * It only refetches data: never reloads the page (which would abort an in-flight upload).
 * The offset is written straight to the DOM (no React state) so the drag stays at 60 fps.
 */

const THRESHOLD = 72;      // rubber-banded px the content must be pulled to trigger a refresh
const REST_OFFSET = 56;    // where it parks while refreshing
const MAX_PULL = 150;      // asymptote of the stretch
const MIN_SPIN_MS = 700;   // the refetch calls are fire-and-forget; keep the spinner up long enough to read
const SPRING = 'transform 520ms cubic-bezier(0.34, 1.56, 0.64, 1)'; // overshoots, then settles
const SNAP = 'transform 220ms ease-out';

/** Finger distance -> displayed distance: roughly 1:0.55 at first, flattening toward MAX_PULL. */
export const rubberBand = (dy: number): number => (dy <= 0 ? 0 : MAX_PULL * (1 - 1 / ((dy * 0.55) / MAX_PULL + 1)));

const reducedMotion = () => typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

/** True when something between the touch target and .pt-body is itself scrolled (it should scroll, not us). */
const innerScrolled = (target: EventTarget | null, container: HTMLElement): boolean => {
    for (let el = target instanceof HTMLElement ? target : null; el && el !== container; el = el.parentElement) {
        if (el.scrollTop > 0) return true;
    }
    return false;
};

export const PullToRefresh: React.FC<{ children: React.ReactNode }> = ({ children }) => {
    const { route, viewer, selectMode, reloadPhotos, reloadAlbums, openAlbum, reloadPeople, openPerson, reloadExplore, reloadTrash } = useStore();
    const wrapRef = useRef<HTMLDivElement>(null);
    const iconRef = useRef<HTMLDivElement>(null);

    // Whether the current page has something to refresh, and what refreshing does.
    const refresh = useCallback((): (() => void) | null => {
        switch (route.page) {
            case 'gallery': return reloadPhotos;
            case 'albums': return () => { reloadAlbums(); if (route.params.albumId) void openAlbum(route.params.albumId); };
            case 'people': return reloadPeople;
            case 'person': return () => { reloadPeople(); if (route.params.personId) openPerson(route.params.personId); };
            case 'explore': return reloadExplore;
            case 'trash': return () => { void reloadTrash(); };
            default: return null;
        }
    }, [route, reloadPhotos, reloadAlbums, openAlbum, reloadPeople, openPerson, reloadExplore, reloadTrash]);

    // The gesture handlers live for the whole mount; they read the latest values from here.
    const latest = useRef({ refresh, blocked: false });
    latest.current = { refresh, blocked: Boolean(viewer) || selectMode };

    useEffect(() => {
        const container = wrapRef.current?.parentElement;
        const wrap = wrapRef.current;
        const icon = iconRef.current;
        if (!container || !wrap || !icon) return undefined;

        let startY = 0;
        let startX = 0;
        let tracking = false;   // finger down at the top, direction still undecided or pulling
        let pulling = false;    // committed to the pull (we own the gesture)
        let refreshing = false;
        let offset = 0;
        let timer: ReturnType<typeof setTimeout> | null = null;

        const paint = (px: number, transition: string) => {
            offset = px;
            wrap.style.transition = transition;
            wrap.style.transform = px ? `translate3d(0, ${px}px, 0)` : '';
            wrap.style.willChange = px ? 'transform' : '';
            icon.style.opacity = String(Math.min(1, px / (THRESHOLD * 0.6)));
            icon.dataset.ready = px >= THRESHOLD ? 'true' : 'false';
        };

        const springBack = () => paint(0, reducedMotion() ? 'none' : SPRING);

        const onStart = (e: TouchEvent) => {
            tracking = false;
            pulling = false;
            if (refreshing || e.touches.length !== 1) return;
            if (latest.current.blocked || !latest.current.refresh()) return;
            if (container.scrollTop > 0 || innerScrolled(e.target, container)) return;
            startY = e.touches[0].clientY;
            startX = e.touches[0].clientX;
            tracking = true;
        };

        const onMove = (e: TouchEvent) => {
            if (!tracking) return;
            if (e.touches.length !== 1) { // a second finger (pinch-zoom): hand the gesture back
                tracking = false;
                if (pulling) { pulling = false; springBack(); }
                return;
            }
            const dy = e.touches[0].clientY - startY;
            const dx = e.touches[0].clientX - startX;
            if (!pulling) {
                if (Math.abs(dx) > Math.abs(dy) && Math.abs(dx) > 8) { tracking = false; return; } // sideways swipe
                if (dy < -4 || container.scrollTop > 0) { tracking = false; return; }              // scrolling down the page
                if (dy < 8) return;                                                                 // not yet a pull
                pulling = true;
            }
            if (e.cancelable) e.preventDefault(); // we own it: no native bounce or browser reload gesture
            paint(rubberBand(dy), 'none');
        };

        const onEnd = () => {
            if (!pulling) { tracking = false; return; }
            tracking = false;
            pulling = false;
            const run = latest.current.refresh();
            if (offset < THRESHOLD || !run) { paint(0, reducedMotion() ? 'none' : SNAP); return; }
            refreshing = true;
            icon.dataset.busy = 'true';
            paint(REST_OFFSET, reducedMotion() ? 'none' : SNAP);
            try { run(); } catch { /* the page's own error handling reports failures */ }
            timer = setTimeout(() => {
                refreshing = false;
                icon.dataset.busy = 'false';
                springBack();
            }, MIN_SPIN_MS);
        };

        container.addEventListener('touchstart', onStart, { passive: true });
        container.addEventListener('touchmove', onMove, { passive: false });
        container.addEventListener('touchend', onEnd, { passive: true });
        container.addEventListener('touchcancel', onEnd, { passive: true });
        return () => {
            container.removeEventListener('touchstart', onStart);
            container.removeEventListener('touchmove', onMove);
            container.removeEventListener('touchend', onEnd);
            container.removeEventListener('touchcancel', onEnd);
            if (timer) clearTimeout(timer);
            wrap.style.transform = '';
            wrap.style.transition = '';
        };
    }, []);

    return (
        <div className="pt-ptr" ref={wrapRef}>
            <div className="pt-ptr-indicator" ref={iconRef} aria-hidden="true" data-ready="false" data-busy="false">
                <ArrowDown className="pt-ptr-arrow" size={20} />
                <Loader2 className="pt-ptr-spin" size={20} />
            </div>
            {children}
        </div>
    );
};
