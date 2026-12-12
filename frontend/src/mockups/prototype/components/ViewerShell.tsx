import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { RotateCcw as ArrowUturnLeftIcon, RotateCw as ArrowUturnRightIcon, ZoomOut as MagnifyingGlassMinusIcon, ZoomIn as MagnifyingGlassPlusIcon } from 'lucide-react';
import { BackGlyph as ChevronLeftIcon, ChevGlyph as ChevronRightIcon, DownloadGlyph as DownloadIcon } from './RedesignIcons';
import { Spinner } from './bits';
import { TurnedVideoControls } from './TurnedVideoControls';
import { isOpenSwipe, startsInBottomZone } from './bottomSwipeUp';
import ViewerFilmstrip, { type ViewerStrip } from './ViewerFilmstrip';
import { FADE_MS, PAGE_GAP_PX, SLIDE_EASE, SLIDE_MS, commitsSwipe, dragOffset, lockAxis } from './swipeNavigate';

export const ZOOM_MIN = 1;
export const ZOOM_MAX = 4;
export const ZOOM_STEP = 0.5;
/** The floating panel hides itself this long after it was last shown or used. */
export const TOOLS_HIDE_MS = 3000;
/** How far down a one-finger swipe on the photo has to travel to close the viewer. */
const SWIPE_CLOSE_PX = 90;
/** How far down a swipe on the open info panel has to travel to close it. */
const SWIPE_CLOSE_INFO_PX = 60;
/** The longest a dragged-in thumbnail waits over a video for it to have something to show. */
export const VIDEO_READY_MS = 2500;

// Touches that start on these belong to the control, not to the stage's pan, tap and swipe gestures.
const CONTROL_SELECTOR = 'button, input, a, select, textarea, .pt-viewer-tools, .pt-viewer-info, .pt-turned-video-bar, .pt-viewer-film';
const isControl = (target: EventTarget | null) => target instanceof Element && Boolean(target.closest(CONTROL_SELECTOR));

export interface ViewerMedia {
    url: string | null | undefined;
    loading: boolean;
    progress: number;
    status?: string;
}

/** A neighbour's thumbnail, drawn beside the photo while a swipe drags it into view. */
export interface ViewerPeek {
    src: string;
    style?: React.CSSProperties;
}

export interface ViewerShellProps {
    /** Changes whenever the active photo does; resets zoom/pan/rotation. */
    photoKey: string;
    filename: string;
    title: string;
    /** A second, quieter line under the title (the date and time under a place). */
    subtitle?: string;
    index: number;
    count: number;
    /** The photo's stored orientation, in degrees. */
    initialRotation?: number;
    /** Called with the new absolute rotation and the one it replaced. */
    onRotate?: (next: number, previous: number) => void;
    onClose: () => void;
    onStep: (delta: number) => void;
    media: ViewerMedia;
    /** When set the stage plays this instead of showing an image. */
    videoSrc?: string;
    /** Called when the <video> errors. When given, the caller owns failure via `videoFailed`; otherwise the first error is final. */
    onVideoError?: () => void;
    videoFailed?: boolean;
    /** Poster for the player; falls back to the stage image. */
    videoPoster?: string;
    /** A Live Photo's motion clip: a LIVE button plays it over the still. */
    liveSrc?: string;
    fullRes: boolean;
    onToggleFullRes: () => void;
    /** The full-resolution image could not be drawn (a browser that can't decode HEIC, say).
     *  The stage waits for the caller to turn full resolution off instead of showing an error. */
    onFullResFailed?: () => void;
    showFullResControl: boolean;
    onDownloadOriginal: () => void;
    /** Thumbnails of the previous and next photo, shown sliding in beside this one during a swipe. */
    peek?: { prev?: ViewerPeek | null; next?: ViewerPeek | null };
    /** Rendered inside the stage (the info panel). */
    info?: React.ReactNode;
    /** Called when a finger swipes up from the bottom of the screen. Leave unset while the panel is already open. */
    onSwipeUpFromBottom?: () => void;
    /** Set while the info panel is open: a click or tap on the photo or video calls it instead of toggling the floating tools. */
    onDismissInfo?: () => void;
    /** Double-tap (double-click) on an unzoomed photo calls this and shows a heart; return false when it un-liked to show a broken heart instead. While zoomed, double-tap still zooms out. */
    onDoubleTapLike?: () => boolean | void;
    /** Thumbnails under the photo that scroll through all `count` photos. Left out: no strip. */
    strip?: ViewerStrip;
    /** The bottom action bar's groups. */
    bar: React.ReactNode;
}

/** Store-free photo viewer chrome shared by the Gallery's viewer and the
 *  shared album's: top bar, stage with prev/next + swipe, zoom/pan/pinch,
 *  rotate and full-res controls, focus trap and keyboard. What a viewer does
 *  with a photo (rate, album, delete, info) is supplied by the caller. */
/** Top-left corner of a contained image inside its box, inset like iOS's LIVE badge. */
export const liveCorner = (natural: { w: number; h: number } | null, box: { w: number; h: number } | null,
    rotation: number): React.CSSProperties | undefined => {
    if (!natural || !box || !natural.w || !natural.h) return undefined;
    // The image is fitted unrotated, then the CSS rotation turns the drawn rectangle.
    const scale = Math.min(box.w / natural.w, box.h / natural.h);
    const [w, h] = rotation % 180 ? [natural.h * scale, natural.w * scale] : [natural.w * scale, natural.h * scale];
    return { left: Math.round((box.w - w) / 2) + 10, top: Math.round((box.h - h) / 2) + 10 };
};

const ViewerShell: React.FC<ViewerShellProps> = ({
    photoKey, filename, title, subtitle, index, count, initialRotation = 0, onRotate, onClose, onStep,
    media, videoSrc, onVideoError, videoFailed: videoFailedProp, videoPoster, liveSrc, fullRes, onToggleFullRes, onFullResFailed, showFullResControl, onDownloadOriginal, info, onDismissInfo, onSwipeUpFromBottom, onDoubleTapLike, peek, strip, bar,
}) => {
    const { url: mainSrc, loading: fullResLoading, progress: fullResProgress, status: mediaStatus } = media;
    const [rotation, setRotation] = useState(0);
    const [zoom, setZoom] = useState(1);
    // Mirrors `zoom` for the imperative pinch/gesture listeners below, so they
    // can read the current zoom as a pinch baseline without listing `zoom` as
    // an effect dependency -- re-running those effects mid-gesture detaches and
    // reattaches the listeners, dropping events partway through a pinch.
    const zoomRef = useRef(1);
    useEffect(() => { zoomRef.current = zoom; }, [zoom]);
    const [pan, setPan] = useState({ x: 0, y: 0 });
    // Mirrors `pan` for the same reason zoomRef mirrors `zoom`.
    const panStateRef = useRef(pan);
    useEffect(() => { panStateRef.current = pan; }, [pan]);
    // The floating zoom/rotate/full-res panel sits over the top of the photo
    // (it overlaps tall portrait shots), for videos too. It stays hidden until
    // wanted: a tap on the photo or video toggles it, a moving mouse shows it,
    // and it hides itself TOOLS_HIDE_MS after it was last shown or used.
    const [showTools, setShowTools] = useState(false);
    // Bumped on every show or use, to restart the hide timer.
    const [toolsNudge, setToolsNudge] = useState(0);
    const [toolsHovered, setToolsHovered] = useState(false);
    const lastNudgeRef = useRef(0);
    const revealTools = useCallback(() => {
        setShowTools(true);
        // A moving mouse calls this per event; restarting the timer a few times a second is plenty.
        const now = Date.now();
        if (now - lastNudgeRef.current > 250) {
            lastNudgeRef.current = now;
            setToolsNudge((n) => n + 1);
        }
    }, []);
    const onDismissInfoRef = useRef(onDismissInfo);
    useEffect(() => { onDismissInfoRef.current = onDismissInfo; }, [onDismissInfo]);
    // A tap on the photo or video first closes an open info panel and does nothing else.
    const dismissInfo = useCallback(() => {
        const dismiss = onDismissInfoRef.current;
        if (!dismiss) return false;
        dismiss();
        return true;
    }, []);
    const toggleTools = useCallback(() => {
        if (dismissInfo()) return;
        setShowTools((v) => !v);
        setToolsNudge((n) => n + 1);
    }, [dismissInfo]);
    useEffect(() => {
        // Stays up while the mouse rests on it or a full-resolution download shows its progress.
        if (!showTools || toolsHovered || fullResLoading) return undefined;
        const timer = window.setTimeout(() => setShowTools(false), TOOLS_HIDE_MS);
        return () => window.clearTimeout(timer);
    }, [showTools, toolsHovered, fullResLoading, toolsNudge]);
    // A tap toggles the panel, but a mouse click only shows it: the mouse already showed it by moving.
    const pointerTypeRef = useRef('');
    const panRef = useRef<{ x: number; y: number; px: number; py: number } | null>(null);
    const onRotateRef = useRef(onRotate);
    useEffect(() => { onRotateRef.current = onRotate; }, [onRotate]);
    const previousRotationRef = useRef(0);

    // Reset transient view state whenever the active photo changes. Keyed on the
    // photo only, deliberately not its rotation: persisting a new rotation
    // writes it back to the store, and that must not clobber the user's
    // just-applied in-session rotation.
    useEffect(() => {
        const start = initialRotation ? ((initialRotation % 360) + 360) % 360 : 0;
        previousRotationRef.current = start;
        setRotation(start);
        setZoom(1);
        setPan({ x: 0, y: 0 });
        setShowTools(false);
        setToolsHovered(false);
    }, [photoKey]); // eslint-disable-line react-hooks/exhaustive-deps

    const displayRotation = ((rotation % 360) + 360) % 360;
    // Defense in depth: a tier whose fetch succeeds (200, bytes arrive) but whose
    // content the browser can't decode as an image shows up here, as the <img>
    // onError, not as a network error. Treated like the hook's 'unavailable'.
    const [decodeFailed, setDecodeFailed] = useState(false);
    useEffect(() => { setDecodeFailed(false); }, [mainSrc]);
    // A full-resolution original this browser can't draw (HEIC outside Safari) isn't "unsupported":
    // the preview still works. The stage shows loading while the caller turns full resolution off.
    const [fullResFailedSrc, setFullResFailedSrc] = useState<string | null>(null);
    useEffect(() => { setFullResFailedSrc(null); }, [photoKey]);
    useEffect(() => {
        if (fullRes && mainSrc && mainSrc === fullResFailedSrc) onFullResFailed?.();
    }, [fullRes, mainSrc, fullResFailedSrc]); // eslint-disable-line react-hooks/exhaustive-deps
    const fullResBroken = Boolean(mainSrc) && mainSrc === fullResFailedSrc;
    const [videoErrored, setVideoErrored] = useState(false);
    useEffect(() => { setVideoErrored(false); }, [videoSrc, photoKey]);
    const [livePlaying, setLivePlaying] = useState(false);
    useEffect(() => { setLivePlaying(false); }, [photoKey]);
    const videoFailed = onVideoError ? Boolean(videoFailedProp) : videoErrored;
    const swipeRef = useRef<{ x: number; y: number; t: number; axis: 'x' | 'y' | null } | null>(null);
    // A swipe up that began at the bottom edge (see bottomSwipeUp). Tracked on the root so it also covers the action bar.
    const bottomSwipeRef = useRef<{ x: number; y: number; t: number } | null>(null);
    // A swipe down that began on the open info panel (scrolled to its top) closes the panel.
    const infoSwipeRef = useRef<{ x: number; y: number } | null>(null);
    // Zoom and pan are for photos; a video's stage never scales, so pinch and wheel leave it alone.
    const zoomableRef = useRef(!videoSrc);
    zoomableRef.current = !videoSrc;

    const photoRef = useRef<HTMLDivElement>(null);
    // Where the still is drawn inside the stage (object-fit: contain), so the LIVE button sits on the
    // photo's own corner rather than the stage's.
    const [natural, setNatural] = useState<{ w: number; h: number } | null>(null);
    const [box, setBox] = useState<{ w: number; h: number } | null>(null);
    useEffect(() => {
        const el = photoRef.current;
        if (!el || typeof ResizeObserver === 'undefined') return;
        const observer = new ResizeObserver(() => setBox({ w: el.clientWidth, h: el.clientHeight }));
        observer.observe(el);
        return () => observer.disconnect();
    }, []);
    useEffect(() => { setNatural(null); }, [photoKey]);
    // The <img> keeps painting the previous photo until the next one has loaded, so after a step the
    // title changes but the picture does not. Hide the still until the new photo's own load fires
    // (the preview -> full resolution swap keeps its photoKey, so the preview stays up meanwhile).
    const [loadedKey, setLoadedKey] = useState<string | null>(null);
    const stillStale = loadedKey !== photoKey;
    useEffect(() => { if (!stillStale) setHeldPeek(null); }, [stillStale]);
    // Only an <img> reports loading. A video is ready once it has something to paint: its poster, or
    // without one its first frame. Until then the thumbnail stays over it, else iOS shows a black box.
    const nothingToLoad = videoFailed || decodeFailed || mediaStatus !== undefined;
    // A video whose thumbnail was never made: drop the poster and let the first frame stand in.
    const [brokenPoster, setBrokenPoster] = useState<string | null>(null);
    const readyRef = useRef<number[]>([]);
    // Two frames on, so the video has drawn what just arrived before the thumbnail over it goes.
    const videoReady = useCallback((key: string) => {
        readyRef.current.push(window.requestAnimationFrame(() => {
            readyRef.current.push(window.requestAnimationFrame(() => setLoadedKey(key)));
        }));
    }, []);
    useEffect(() => () => { readyRef.current.forEach((id) => window.cancelAnimationFrame(id)); readyRef.current = []; }, [photoKey]);
    useEffect(() => {
        if (nothingToLoad) { setLoadedKey(photoKey); return undefined; }
        if (!videoSrc) return undefined;
        let active = true;
        // Never leave the thumbnail over a video that reports nothing (iOS may not preload a frame).
        const fallback = window.setTimeout(() => setLoadedKey(photoKey), VIDEO_READY_MS);
        if (videoPoster) {
            const poster = new Image();
            poster.onload = () => { if (active) videoReady(photoKey); };
            poster.onerror = () => { if (active) setBrokenPoster(videoPoster); };
            poster.src = videoPoster;
        }
        return () => { active = false; window.clearTimeout(fallback); };
    }, [photoKey, videoSrc, videoPoster, nothingToLoad, videoReady]);
    const posterBroken = Boolean(videoPoster) && brokenPoster === videoPoster;

    // A rotated video turns its drawing, not its box. At a quarter turn the box swaps width and
    // height (centred on the stage) so object-fit: contain fills the stage with the turned picture.
    const videoRef = useRef<HTMLVideoElement>(null);
    const videoTurned = Boolean(videoSrc) && displayRotation !== 0;
    const quarterTurn = displayRotation % 180 !== 0;
    const turnedVideoBox: React.CSSProperties | undefined = videoTurned && quarterTurn && box
        ? { width: box.h, height: box.w, left: (box.w - box.h) / 2, top: (box.h - box.w) / 2 }
        : undefined;
    // The poster's baked play icon is 36% of the drawn picture's short edge; the upright play
    // button covers it (see TurnedVideoControls).
    const turnedDisc = (() => {
        if (!natural || !box || !natural.w || !natural.h) return 64;
        const [w, h] = quarterTurn ? [box.h, box.w] : [box.w, box.h];
        const scale = Math.min(w / natural.w, h / natural.h);
        return Math.max(64, Math.round(Math.min(natural.w, natural.h) * scale * 0.42));
    })();
    // Focus management for the modal (HIG: a modal traps focus and restores it
    // to the trigger on close).
    const rootRef = useRef<HTMLDivElement>(null);
    const restoreFocusRef = useRef<HTMLElement | null>(null);
    useEffect(() => {
                restoreFocusRef.current = (document.activeElement as HTMLElement) ?? null;
        // Focus the dialog itself so Tab starts inside it and SR announces it.
        rootRef.current?.focus();
        return () => {
            const el = restoreFocusRef.current;
            if (el && typeof el.focus === 'function' && document.contains(el)) el.focus();
        };
    }, []);

    const resetZoom = useCallback(() => { setZoom(1); setPan({ x: 0, y: 0 }); }, []);
    const zoomBy = useCallback((delta: number) => {
        if (!zoomableRef.current) return;
        setZoom((z) => {
            const next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, +(z + delta).toFixed(2)));
            if (next === 1) setPan({ x: 0, y: 0 });
            return next;
        });
    }, []);
    // Zooms toward a screen point (a click, cursor position, or pinch/gesture
    // center) instead of always scaling around the image's own center -- the
    // standard "zoom toward where you clicked/pinched" lightbox behavior.
    // Keeps whatever content point was under (clientX, clientY) under it after
    // the zoom change: with the transform as `translate(pan) scale(zoom)`
    // around the container's center, that point stays fixed when
    // `pan' = pan*ratio + offsetFromCenter*(1-ratio)`, ratio = newZoom/oldZoom.
    const zoomAtPoint = useCallback((targetZoom: number, clientX: number, clientY: number) => {
        const oldZoom = zoomRef.current;
        const next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, +targetZoom.toFixed(3)));
        // Read by the next wheel event before React re-renders, so fast scrolling accumulates.
        zoomRef.current = next;
        if (next === 1) {
            setZoom(1);
            setPan({ x: 0, y: 0 });
            return;
        }
        const rect = photoRef.current?.getBoundingClientRect();
        if (rect && next !== oldZoom) {
            const ratio = next / oldZoom;
            const offsetX = clientX - (rect.left + rect.width / 2);
            const offsetY = clientY - (rect.top + rect.height / 2);
            setPan((p) => ({
                x: p.x * ratio + offsetX * (1 - ratio),
                y: p.y * ratio + offsetY * (1 - ratio),
            }));
        }
        setZoom(next);
    }, []);

    const rotate = useCallback((delta: number) => {
        setRotation((r) => {
            const next = ((r + delta) % 360 + 360) % 360;
            onRotateRef.current?.(next, previousRotationRef.current);
            return next;
        });
    }, []);

    // Zoom listeners (wheel/gesture/touch) bind here, to the whole media area,
    // not just the image element -- a real pinch or ctrl+scroll rarely lands
    // exactly on the photo, and when it lands on the surrounding stage the
    // browser was zooming the *page* instead (reported "page zooms instead").
    const stageWrapRef = useRef<HTMLDivElement>(null);

    useEffect(() => {
        const onKey = (e: KeyboardEvent) => {
            if (e.key === 'Escape') onClose();
            if (e.key === 'ArrowLeft') onStep(-1);
            if (e.key === 'ArrowRight') onStep(1);
            if (e.key === '+' || e.key === '=') zoomBy(ZOOM_STEP);
            if (e.key === '-' || e.key === '_') zoomBy(-ZOOM_STEP);
            if (e.key === 'Tab') {
                // Trap Tab within the dialog so focus can't wander to the
                // (visually hidden) page behind the overlay.
                const root = rootRef.current;
                if (!root) return;
                const focusables = Array.from(
                    root.querySelectorAll<HTMLElement>(
                        'button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
                    ),
                ).filter((el) => el.offsetParent !== null || el === root);
                if (!focusables.length) { e.preventDefault(); root.focus(); return; }
                const first = focusables[0];
                const last = focusables[focusables.length - 1];
                const active = document.activeElement as HTMLElement;
                if (e.shiftKey && (active === first || active === root)) {
                    e.preventDefault();
                    last.focus();
                } else if (!e.shiftKey && active === last) {
                    e.preventDefault();
                    first.focus();
                }
            }
        };
        document.addEventListener('keydown', onKey);
        return () => document.removeEventListener('keydown', onKey);
    }, [onClose, onStep, zoomBy]);

    useEffect(() => {
        const el = stageWrapRef.current;
        if (!el) return undefined;
        // The viewer is a full-screen overlay with nothing to scroll, so a plain wheel zooms at the cursor.
        // Steps scale with the wheel delta: a mouse notch (~100) zooms ~28%, trackpad scrolls and
        // pinches (ctrl+wheel, small deltas) zoom smoothly.
        const onWheel = (e: WheelEvent) => {
            e.preventDefault();
            if (!zoomableRef.current) return;
            const delta = Math.max(-100, Math.min(100, e.deltaY));
            zoomAtPoint(zoomRef.current * Math.exp(-delta / (e.ctrlKey ? 100 : 400)), e.clientX, e.clientY);
        };
        el.addEventListener('wheel', onWheel, { passive: false });
        return () => el.removeEventListener('wheel', onWheel);
        // photoKey gates re-attachment: the viewer renders null while closed,
        // so the ref is null on the initial mount and only becomes the real
        // element once a photo opens -- without re-running here, the listener
        // would never attach and pinch/scroll-zoom silently no-ops.
    }, [zoomAtPoint, photoKey]);

    // Two-finger trackpad pinch on desktop: Chrome/Firefox report it as a
    // ctrl/cmd+wheel event (handled above); Safari instead fires its
    // non-standard gesture* events, which never carry a ctrlKey wheel at all.
    const gestureStartRef = useRef<{ zoom: number; pan: { x: number; y: number }; offsetX: number; offsetY: number }>({
        zoom: 1, pan: { x: 0, y: 0 }, offsetX: 0, offsetY: 0,
    });
    useEffect(() => {
        const el = stageWrapRef.current;
        if (!el) return undefined;
        const onGestureStart = (e: Event) => {
            e.preventDefault();
            const { clientX, clientY } = e as unknown as { clientX?: number; clientY?: number };
            const rect = photoRef.current?.getBoundingClientRect();
            const hasPoint = rect && typeof clientX === 'number' && typeof clientY === 'number';
            gestureStartRef.current = {
                zoom: zoomRef.current,
                pan: panStateRef.current,
                offsetX: hasPoint ? clientX - (rect.left + rect.width / 2) : 0,
                offsetY: hasPoint ? clientY - (rect.top + rect.height / 2) : 0,
            };
        };
        const onGestureChange = (e: Event) => {
            e.preventDefault();
            if (!zoomableRef.current) return;
            const scale = (e as unknown as { scale: number }).scale;
            const start = gestureStartRef.current;
            const next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, +(start.zoom * scale).toFixed(2)));
            if (next === 1) {
                setPan({ x: 0, y: 0 });
            } else {
                const ratio = next / start.zoom;
                setPan({
                    x: start.pan.x * ratio + start.offsetX * (1 - ratio),
                    y: start.pan.y * ratio + start.offsetY * (1 - ratio),
                });
            }
            setZoom(next);
        };
        const onGestureEnd = (e: Event) => e.preventDefault();
        el.addEventListener('gesturestart', onGestureStart);
        el.addEventListener('gesturechange', onGestureChange);
        el.addEventListener('gestureend', onGestureEnd);
        return () => {
            el.removeEventListener('gesturestart', onGestureStart);
            el.removeEventListener('gesturechange', onGestureChange);
            el.removeEventListener('gestureend', onGestureEnd);
        };
    }, [photoKey]);

    // iOS Safari two-finger pinch via touch events -- its gesture* events are
    // unreliable inside a position:fixed overlay, so drive zoom from raw touch
    // points. touch-action:none on .pt-viewer-photo (see CSS) stops the browser
    // from claiming the gesture for its own page-zoom; passive:false lets us
    // preventDefault so the pinch scales the photo instead of the page.
    const touchPinchRef = useRef<{ dist: number; zoom: number; pan: { x: number; y: number }; offsetX: number; offsetY: number } | null>(null);
    // Single-finger drag-to-pan while zoomed. The mouse handlers on
    // .pt-viewer-photo cover pointer devices, but touch devices never get those
    // synthesized reliably, so a pinched-in photo couldn't be moved around on
    // mobile (reported: "can't pan the zoom"). Baseline (px,py) is seeded from
    // the current pan and deltas are measured from the finger's start point.
    const touchPanRef = useRef<{ x: number; y: number; px: number; py: number } | null>(null);
    // Claiming a zoomed photo's touches for panning (preventDefault) also cancels
    // the click a tap would make, so while zoomed a tap is recognised here instead:
    // one tap toggles the panel, two quick taps zoom back out.
    const tapRef = useRef<{ x: number; y: number; t: number } | null>(null);
    // Last click on the photo and the heart-burst counter for double-tap-to-like.
    const lastClickRef = useRef<{ x: number; y: number; t: number } | null>(null);
    const [heart, setHeart] = useState<{ key: number; x: number; y: number; liked: boolean } | null>(null);
    const lastTapRef = useRef<{ x: number; y: number; t: number } | null>(null);
    useEffect(() => {
        const el = stageWrapRef.current;
        if (!el) return undefined;
        const touchDist = (t: TouchList) => t.length >= 2 ? Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY) : 0;
        const touchMid = (t: TouchList) => ({ x: (t[0].clientX + t[1].clientX) / 2, y: (t[0].clientY + t[1].clientY) / 2 });
        const seedPan = (t: Touch) => {
            touchPanRef.current = { x: t.clientX, y: t.clientY, px: panStateRef.current.x, py: panStateRef.current.y };
        };
        const onTouchStart = (e: TouchEvent) => {
            tapRef.current = null;
            if (!zoomableRef.current) return;
            if (e.touches.length === 1 && isControl(e.target)) return;
            if (e.touches.length === 2) {
                e.preventDefault();
                const mid = touchMid(e.touches);
                const rect = photoRef.current?.getBoundingClientRect();
                touchPinchRef.current = {
                    dist: touchDist(e.touches) || 1,
                    zoom: zoomRef.current,
                    pan: panStateRef.current,
                    offsetX: rect ? mid.x - (rect.left + rect.width / 2) : 0,
                    offsetY: rect ? mid.y - (rect.top + rect.height / 2) : 0,
                };
                // A second finger starts a pinch, so drop any single-finger pan.
                touchPanRef.current = null;
            } else if (e.touches.length === 1 && zoomRef.current > 1) {
                // Only claim the single-finger gesture when zoomed -- otherwise
                // leave it to the swipe-to-navigate handler on .pt-viewer-stage.
                e.preventDefault();
                seedPan(e.touches[0]);
                tapRef.current = { x: e.touches[0].clientX, y: e.touches[0].clientY, t: e.timeStamp };
            }
        };
        const onTouchMove = (e: TouchEvent) => {
            const tap = tapRef.current;
            if (tap && (e.touches.length !== 1 || Math.hypot(e.touches[0].clientX - tap.x, e.touches[0].clientY - tap.y) > 10)) {
                tapRef.current = null;
            }
            if (e.touches.length >= 2 && touchPinchRef.current) {
                e.preventDefault();
                const start = touchPinchRef.current;
                const ratio = touchDist(e.touches) / start.dist;
                const next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, +(start.zoom * ratio).toFixed(2)));
                if (next === 1) {
                    setPan({ x: 0, y: 0 });
                } else {
                    const zoomRatio = next / start.zoom;
                    setPan({
                        x: start.pan.x * zoomRatio + start.offsetX * (1 - zoomRatio),
                        y: start.pan.y * zoomRatio + start.offsetY * (1 - zoomRatio),
                    });
                }
                setZoom(next);
            } else if (e.touches.length === 1 && zoomRef.current > 1) {
                e.preventDefault();
                // Seed lazily if the drag began before zoom, or after lifting one
                // finger out of a pinch, so the photo doesn't jump.
                if (!touchPanRef.current) { seedPan(e.touches[0]); return; }
                const start = touchPanRef.current;
                const t = e.touches[0];
                setPan({ x: start.px + (t.clientX - start.x), y: start.py + (t.clientY - start.y) });
            }
        };
        const onTouchEnd = (e: TouchEvent) => {
            if (e.touches.length < 2) touchPinchRef.current = null;
            const tap = tapRef.current;
            tapRef.current = null;
            if (tap && e.touches.length === 0 && e.type === 'touchend' && e.timeStamp - tap.t < 300) {
                const last = lastTapRef.current;
                if (last && tap.t - last.t < 350 && Math.hypot(tap.x - last.x, tap.y - last.y) < 40) {
                    lastTapRef.current = null;
                    resetZoom();
                } else {
                    lastTapRef.current = tap;
                    toggleTools();
                }
            }
            if (e.touches.length === 0) {
                touchPanRef.current = null;
            } else if (e.touches.length === 1 && zoomRef.current > 1) {
                // Transitioning from pinch (2 fingers) down to one: re-seed the
                // pan baseline against the remaining finger so it doesn't jump.
                seedPan(e.touches[0]);
            }
        };
        el.addEventListener('touchstart', onTouchStart, { passive: false });
        el.addEventListener('touchmove', onTouchMove, { passive: false });
        el.addEventListener('touchend', onTouchEnd);
        el.addEventListener('touchcancel', onTouchEnd);
        return () => {
            el.removeEventListener('touchstart', onTouchStart);
            el.removeEventListener('touchmove', onTouchMove);
            el.removeEventListener('touchend', onTouchEnd);
            el.removeEventListener('touchcancel', onTouchEnd);
        };
    }, [photoKey, resetZoom, toggleTools]);
    const zoomed = zoom > 1;

    // Swipe sideways to step: the photo follows the finger (styled directly, like dragDown, so a
    // touchmove does not redraw the viewer). A committed swipe slides the photo off, steps, and the
    // next photo slides in from the other side; a short one springs back. Not while zoomed. With
    // prefers-reduced-motion the photo still follows the finger (that is direct manipulation) but nothing
    // animates: a committed swipe steps at once and a short one snaps back.
    const slideBusyRef = useRef(false);
    const slideEnterRef = useRef<{ dir: number; img: ViewerPeek | null } | null>(null);
    // Reduce Motion: no slide, but the next photo fades in rather than cutting.
    const fadeEnterRef = useRef(false);
    const peekRef = useRef(peek);
    peekRef.current = peek;
    const peekPrevRef = useRef<HTMLDivElement>(null);
    const peekNextRef = useRef<HTMLDivElement>(null);
    // The neighbour that was dragged in stays up, in place, until the real photo has loaded behind it.
    const [heldPeek, setHeldPeek] = useState<ViewerPeek | null>(null);
    const stageWidth = () => (stageRef.current?.clientWidth || window.innerWidth) + PAGE_GAP_PX;
    const slideTimersRef = useRef<number[]>([]);
    const onStepRef = useRef(onStep);
    onStepRef.current = onStep;
    const indexRef = useRef({ index, count });
    indexRef.current = { index, count };
    const canStep = (dir: number) => {
        const next = indexRef.current.index + dir;
        return next >= 0 && next < indexRef.current.count;
    };
    const prefersReducedMotion = () => typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const slideTo = (x: number, animate: boolean) => {
        const photo = photoRef.current;
        if (!photo) return;
        // Reduce Motion drops the animations (settling, sliding out and in), not the finger-following drag.
        const transition = animate && !prefersReducedMotion() ? `transform ${SLIDE_MS}ms ${SLIDE_EASE}` : 'none';
        photo.style.transition = transition;
        photo.style.transform = x ? `translateX(${x}px)` : '';
        const w = stageWidth();
        ([[peekPrevRef.current, -w], [peekNextRef.current, w]] as const).forEach(([el, rest]) => {
            if (!el) return;
            el.style.transition = transition;
            el.style.transform = `translateX(${x + rest}px)`;
        });
    };
    // The step a slide-out is still waiting to make, so a new swipe can make it at once instead of being dropped.
    const pendingStepRef = useRef<{ dir: number; img: ViewerPeek | null } | null>(null);
    const commitStep = (dir: number) => {
        if (prefersReducedMotion()) { slideTo(0, false); fadeEnterRef.current = true; onStepRef.current(dir); return; }
        const width = stageWidth();
        // With peeks on, a neighbour without a thumbnail was dragged in as a blank tile: hold that (empty
        // src), never a gap. Without peeks there is nothing on screen to hold, so the new photo slides in.
        const side = dir > 0 ? peekRef.current?.next : peekRef.current?.prev;
        const img: ViewerPeek | null = side ?? (peekRef.current ? { src: '' } : null);
        slideBusyRef.current = true;
        pendingStepRef.current = { dir, img };
        slideTo(-dir * width, true);
        slideTimersRef.current.push(window.setTimeout(() => {
            const pending = pendingStepRef.current;
            pendingStepRef.current = null;
            if (!pending) return;
            slideEnterRef.current = pending;
            onStepRef.current(dir);
            // The caller did not move to another photo: put this one back rather than leave it off screen.
            slideTimersRef.current.push(window.setTimeout(() => {
                if (slideEnterRef.current === null) return;
                slideEnterRef.current = null;
                slideBusyRef.current = false;
                slideTo(0, true);
            }, 150));
        }, SLIDE_MS));
    };
    // A new touch while a slide is still settling must not be dropped, whatever the animation has left to do:
    // make the step it was waiting for right now, snap everything to rest, and let the new swipe start.
    const settleSlide = () => {
        slideTimersRef.current.forEach((id) => window.clearTimeout(id));
        slideTimersRef.current = [];
        const pending = pendingStepRef.current;
        pendingStepRef.current = null;
        if (pending) {
            slideEnterRef.current = pending;
            onStepRef.current(pending.dir);
        }
        slideBusyRef.current = false;
        if (!pending) slideTo(0, false);
    };
    useLayoutEffect(() => {
        const enter = slideEnterRef.current;
        slideEnterRef.current = null;
        const fade = fadeEnterRef.current;
        fadeEnterRef.current = false;
        if (!enter) {
            slideTo(0, false);
            slideBusyRef.current = false;
            // Web Animations, not a CSS transition: Reduce Motion zeroes every CSS transition duration.
            if (fade) photoRef.current?.animate?.([{ opacity: 0 }, { opacity: 1 }], { duration: FADE_MS, easing: 'ease-out' });
            return;
        }
        if (enter.img) {
            // The neighbour is already on screen where the photo belongs: no second slide, just hold it.
            slideTo(0, false);
            setHeldPeek(enter.img);
            slideBusyRef.current = false;
            return;
        }
        const dir = enter.dir;
        const photo = photoRef.current;
        if (!photo) return;
        slideTo(dir * stageWidth(), false);
        void photo.offsetWidth; // commit the start position before animating to rest
        slideTo(0, true);
        slideTimersRef.current.push(window.setTimeout(() => { slideBusyRef.current = false; }, SLIDE_MS));
    }, [photoKey]); // eslint-disable-line react-hooks/exhaustive-deps
    useEffect(() => () => { slideTimersRef.current.forEach((id) => window.clearTimeout(id)); }, []);

    // Swipe down on the photo to close, like Back. The stage follows the finger
    // and the backdrop thins out so the page behind shows through; letting go
    // short of SWIPE_CLOSE_PX springs it back. Styled directly: a re-render per
    // touchmove would redraw the whole viewer.
    const stageRef = useRef<HTMLDivElement>(null);
    const dragDown = (dy: number) => {
        const stage = stageRef.current;
        const root = rootRef.current;
        if (!stage || !root) return;
        const fade = Math.min(1, dy / (SWIPE_CLOSE_PX * 3));
        stage.style.transition = dy ? 'none' : '';
        stage.style.transform = dy ? `translateY(${dy}px) scale(${1 - fade * 0.15})` : '';
        root.style.transition = dy ? 'none' : '';
        root.style.backgroundColor = dy ? `rgba(14, 13, 11, ${1 - fade * 0.7})` : '';
        root.classList.toggle('dragging-down', dy > 0);
    };

    return (
        <div
            ref={rootRef}
            tabIndex={-1}
            className={`pt-viewer${showTools ? ' tools-visible' : ''}`}
            role="dialog"
            aria-modal="true"
            aria-label="Photo viewer"
            onTouchStart={(e) => {
                const t = e.touches[0];
                const panel = e.target instanceof Element ? e.target.closest('.pt-viewer-info') : null;
                infoSwipeRef.current = onDismissInfo && panel && e.touches.length === 1 && panel.scrollTop <= 0
                    ? { x: t.clientX, y: t.clientY }
                    : null;
                bottomSwipeRef.current = onSwipeUpFromBottom && e.touches.length === 1 && !zoomed && !isControl(e.target)
                    && startsInBottomZone(t.clientY, window.innerHeight)
                    ? { x: t.clientX, y: t.clientY, t: e.timeStamp }
                    : null;
            }}
            onTouchMove={(e) => {
                if (e.touches.length !== 1) { bottomSwipeRef.current = null; infoSwipeRef.current = null; }
            }}
            onTouchEnd={(e) => {
                const start = bottomSwipeRef.current;
                bottomSwipeRef.current = null;
                const t = e.changedTouches[0];
                const infoStart = infoSwipeRef.current;
                infoSwipeRef.current = null;
                if (infoStart && t) {
                    const dx = t.clientX - infoStart.x;
                    const dy = t.clientY - infoStart.y;
                    if (dy >= SWIPE_CLOSE_INFO_PX && dy > Math.abs(dx) * 1.5) dismissInfo();
                }
                if (start && t && isOpenSwipe(t.clientX - start.x, t.clientY - start.y, e.timeStamp - start.t)) onSwipeUpFromBottom?.();
            }}
            onTouchCancel={() => { bottomSwipeRef.current = null; infoSwipeRef.current = null; }}
        >
            {heart && (
                // Over everything, at the tap, like Instagram's: a solid white heart pops, holds a beat, floats up
                // and fades. An un-like plays a heart that splits in two, so a double-tap always answers.
                <span key={heart.key} className={`pt-viewer-heart${heart.liked ? '' : ' broken'}`} data-testid="viewer-heart" aria-hidden="true" style={{ left: heart.x, top: heart.y }}>
                    <svg viewBox="0 0 24 24">
                        <defs>
                            <clipPath id="pt-heart-l"><path d="M0 0H12.4L10.6 6.5 13.6 10.5 10.8 14.5 12.6 24H0Z" /></clipPath>
                            <clipPath id="pt-heart-r"><path d="M24 0H12.4L10.6 6.5 13.6 10.5 10.8 14.5 12.6 24H24Z" /></clipPath>
                        </defs>
                        {heart.liked ? <path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /> : (
                            <>
                                <g clipPath="url(#pt-heart-l)" className="half l"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /></g>
                                <g clipPath="url(#pt-heart-r)" className="half r"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" /></g>
                            </>
                        )}
                    </svg>
                </span>
            )}
            <div className="pt-viewer-top">
                <button type="button" className="pt-viewer-back" onClick={onClose} aria-label="Back" title="Back">
                    <ChevronLeftIcon />
                </button>
                <span className="pt-viewer-title">
                    <b>{title}</b>
                    {subtitle && <small>{subtitle}</small>}
                </span>
                <span className="pt-viewer-pos">{index + 1} / {count}</span>
            </div>

            <div
                className="pt-viewer-stage-wrap"
                ref={stageWrapRef}
                onPointerDown={(e) => { pointerTypeRef.current = e.pointerType; }}
                onPointerMove={(e) => { if (e.pointerType === 'mouse') revealTools(); }}
            >
                <div
                    ref={stageRef}
                    className="pt-viewer-stage"
                    onTouchStart={(e) => {
                        // A second finger makes it a pinch, never a swipe. A slide still settling is cut short, not waited for.
                        if (e.touches.length === 1 && !zoomed && !isControl(e.target) && slideBusyRef.current) settleSlide();
                        swipeRef.current = e.touches.length === 1 && !zoomed && !isControl(e.target)
                            ? { x: e.touches[0].clientX, y: e.touches[0].clientY, t: e.timeStamp, axis: null }
                            : null;
                        if (!swipeRef.current) dragDown(0);
                    }}
                    onTouchMove={(e) => {
                        const start = swipeRef.current;
                        if (!start) return;
                        if (e.touches.length !== 1) {
                            // A second finger turns it into a pinch: drop the drag and settle the photo.
                            if (start.axis === 'x') slideTo(0, true);
                            swipeRef.current = null;
                            dragDown(0);
                            return;
                        }
                        const dx = e.touches[0].clientX - start.x;
                        const dy = e.touches[0].clientY - start.y;
                        start.axis = start.axis ?? lockAxis(dx, dy);
                        if (start.axis === 'x') {
                            slideTo(dragOffset(dx, canStep(dx < 0 ? 1 : -1)), false);
                        } else if (start.axis === 'y') {
                            dragDown(dy > 0 ? dy : 0);
                        }
                    }}
                    onTouchEnd={(e) => {
                        const start = swipeRef.current;
                        swipeRef.current = null;
                        dragDown(0);
                        if (!start || zoomed || e.changedTouches.length === 0) return;
                        const dx = e.changedTouches[0].clientX - start.x;
                        const dy = e.changedTouches[0].clientY - start.y;
                        const axis = start.axis ?? (Math.abs(dx) > Math.abs(dy) * 1.5 ? 'x' : lockAxis(dx, dy));
                        if (axis === 'x') {
                            const dir = dx < 0 ? 1 : -1;
                            const width = photoRef.current?.clientWidth || window.innerWidth;
                            if (commitsSwipe(dx, e.timeStamp - start.t, width, canStep(dir))) commitStep(dir);
                            else slideTo(0, true);
                        } else if (dy > SWIPE_CLOSE_PX && dy > Math.abs(dx) * 1.5) { if (!dismissInfo()) onClose(); } // with the panel open, the first swipe down only closes it
                    }}
                    onTouchCancel={() => {
                        if (swipeRef.current?.axis === 'x') slideTo(0, true);
                        swipeRef.current = null;
                        dragDown(0);
                    }}
                >
                    <button
                        type="button"
                        className="pt-viewer-nav prev"
                        onClick={() => onStep(-1)}
                        disabled={index === 0}
                        aria-label="Previous"
                    >
                        <ChevronLeftIcon />
                    </button>
                    {/* A neighbour with no thumbnail yet still slides in, as a blank tile, rather than leaving a gap. */}
                    {peek && index > 0 && <div ref={peekPrevRef} className="pt-viewer-peek prev" aria-hidden="true">{peek.prev ? <img src={peek.prev.src} alt="" draggable={false} style={peek.prev.style} /> : <div className="pt-viewer-peek-blank" />}</div>}
                    {peek && index < count - 1 && <div ref={peekNextRef} className="pt-viewer-peek next" aria-hidden="true">{peek.next ? <img src={peek.next.src} alt="" draggable={false} style={peek.next.style} /> : <div className="pt-viewer-peek-blank" />}</div>}
                    {heldPeek && <div className="pt-viewer-peek held" aria-hidden="true">{heldPeek.src ? <img src={heldPeek.src} alt="" draggable={false} style={heldPeek.style} /> : <div className="pt-viewer-peek-blank" />}</div>}
                    <div
                        ref={photoRef}
                        className="pt-viewer-photo"
                        // Tapping the photo toggles the floating tools; a mouse click only shows them.
                        onClick={(e) => {
                            if (dismissInfo()) return;
                            // Two clicks close together on an unzoomed photo like it (detected here rather than via
                            // dblclick, which touch browsers don't deliver reliably on a touch-action:none surface).
                            if (onDoubleTapLike && !zoomed && !videoSrc) {
                                const last = lastClickRef.current;
                                if (last && e.timeStamp - last.t < 350 && Math.hypot(e.clientX - last.x, e.clientY - last.y) < 40) {
                                    lastClickRef.current = null;
                                    // Returns false when it un-liked (a broken heart plays instead of the whole one).
                                    const liked = onDoubleTapLike() !== false;
                                    setHeart((h) => ({ key: (h?.key ?? 0) + 1, x: e.clientX, y: e.clientY, liked }));
                                    return;
                                }
                                lastClickRef.current = { x: e.clientX, y: e.clientY, t: e.timeStamp };
                            }
                            if (pointerTypeRef.current === 'mouse') revealTools(); else toggleTools();
                        }}
                        onDoubleClick={(e) => {
                            if (zoomed) resetZoom();
                            else if (!onDoubleTapLike || videoSrc) zoomAtPoint(zoom + ZOOM_STEP * 2, e.clientX, e.clientY);
                        }}
                        onMouseDown={(e) => { if (zoomed) panRef.current = { x: e.clientX, y: e.clientY, px: pan.x, py: pan.y }; }}
                        onMouseMove={(e) => {
                            const p = panRef.current;
                            if (!p) return;
                            setPan({ x: p.px + (e.clientX - p.x), y: p.py + (e.clientY - p.y) });
                        }}
                        onMouseUp={() => { panRef.current = null; }}
                        onMouseLeave={() => { panRef.current = null; }}
                        style={{ cursor: zoomed ? 'grab' : 'default' }}
                    >
                        {videoSrc && !videoFailed ? (
                            <>
                            {/* A tap shows or hides the floating panel, as on a photo. A mouse click
                                stays the player's (play/pause); the mouse shows the panel by moving. */}
                            <video
                                ref={videoRef}
                                key={videoSrc}
                                className="pt-viewer-img"
                                // The time fragment makes iOS draw the first frame, for a video with no poster.
                                src={videoSrc.includes('#') ? videoSrc : `${videoSrc}#t=0.001`}
                                poster={(posterBroken ? undefined : videoPoster || mainSrc) || undefined}
                                // Native controls turn with a rotated video; TurnedVideoControls stands in.
                                controls={!videoTurned}
                                playsInline
                                preload="metadata"
                                style={videoTurned ? { ...turnedVideoBox, transform: `rotate(${displayRotation}deg)` } : undefined}
                                onLoadedMetadata={(e) => {
                                    setNatural({ w: e.currentTarget.videoWidth, h: e.currentTarget.videoHeight });
                                }}
                                onLoadedData={() => { if (!videoPoster || posterBroken) videoReady(photoKey); }}
                                onClick={(e) => {
                                    e.stopPropagation();
                                    if (dismissInfo()) return;
                                    if (pointerTypeRef.current !== 'mouse') { toggleTools(); return; }
                                    if (!videoTurned) return;
                                    const el = e.currentTarget;
                                    if (el.paused || el.ended) void el.play().catch(() => {}); else el.pause();
                                }}
                                onDoubleClick={(e) => e.stopPropagation()}
                                // Only an error before metadata loaded means "can't play this"; a later one (a seek
                                // past truncated data, a dropped connection) leaves the native player to recover.
                                onError={(e) => {
                                    if (e.currentTarget.readyState >= HTMLMediaElement.HAVE_METADATA) return;
                                    if (onVideoError) onVideoError(); else setVideoErrored(true);
                                }}
                            />
                            {videoTurned && <TurnedVideoControls key={videoSrc} video={videoRef} discSize={turnedDisc} />}
                            </>
                        ) : videoSrc ? (
                            <div className="pt-viewer-unavailable">
                                <p>This video can’t be played in your browser.</p>
                                <button type="button" onClick={onDownloadOriginal}>
                                    <DownloadIcon size={16} aria-hidden="true" />
                                    Download original
                                </button>
                            </div>
                        ) : mainSrc && !decodeFailed && !fullResBroken ? (
                            <>
                            <img
                                className="pt-viewer-img"
                                src={mainSrc}
                                alt={filename}
                                draggable={false}
                                ref={(el) => { if (el && el.complete && el.naturalWidth > 0) setLoadedKey((k) => (k === photoKey ? k : photoKey)); }}
                                style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom}) rotate(${displayRotation}deg)`, ...(stillStale ? { visibility: 'hidden' } : null) }}
                                onError={() => (fullRes && onFullResFailed ? setFullResFailedSrc(mainSrc) : setDecodeFailed(true))}
                                onLoad={(e) => { setLoadedKey(photoKey); setNatural({ w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight }); }}
                            />
                            {stillStale && (
                                <div className="pt-viewer-loading">
                                    <Spinner label="" center={false} />
                                </div>
                            )}
                            </>
                        ) : mediaStatus === 'unavailable' || decodeFailed ? (
                            <div className="pt-viewer-unavailable">
                                <p>Unsupported format — unable to generate a preview.</p>
                                <button
                                    type="button"
                                    onClick={onDownloadOriginal}
                                >
                                    <DownloadIcon size={16} aria-hidden="true" />
                                    Download original
                                </button>
                            </div>
                        ) : (
                            <div className="pt-viewer-loading">
                                <Spinner label="" center={false} />
                                {mediaStatus === 'pending' && <p>Preparing preview…</p>}
                            </div>
                        )}
                        {liveSrc && !videoSrc && mainSrc && !decodeFailed && !fullResBroken && (
                            <>
                                {livePlaying && (
                                    // The motion clip plays once over the still, then hands back to it.
                                    <video
                                        className="pt-viewer-img pt-viewer-live"
                                        src={liveSrc}
                                        autoPlay
                                        muted
                                        playsInline
                                        style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom}) rotate(${displayRotation}deg)` }}
                                        onEnded={() => setLivePlaying(false)}
                                        onError={() => setLivePlaying(false)}
                                    />
                                )}
                                <button
                                    type="button"
                                    className={`pt-viewer-live-toggle${livePlaying ? ' on' : ''}`}
                                    style={liveCorner(natural, box, displayRotation)}
                                    aria-pressed={livePlaying}
                                    aria-label={livePlaying ? 'Stop Live Photo' : 'Play Live Photo'}
                                    onClick={(e) => { e.stopPropagation(); setLivePlaying((v) => !v); }}
                                    onDoubleClick={(e) => e.stopPropagation()}
                                >
                                    LIVE
                                </button>
                            </>
                        )}
                    </div>
                    <button
                        type="button"
                        className="pt-viewer-nav next"
                        onClick={() => onStep(1)}
                        disabled={index === count - 1}
                        aria-label="Next"
                    >
                        <ChevronRightIcon />
                    </button>
                </div>

                {/* Floating zoom / rotate / full-res controls over the stage, shown and hidden the
                    same way for photos and videos. A video gets rotate only: it never zooms, and
                    full resolution is what it already plays. */}
                {!(videoSrc && videoFailed) && (
                <div
                    className="pt-viewer-tools"
                    role="toolbar"
                    aria-label={videoSrc ? 'Video controls' : 'Image controls'}
                    onPointerDown={revealTools}
                    onPointerEnter={(e) => { if (e.pointerType === 'mouse') setToolsHovered(true); }}
                    onPointerLeave={() => setToolsHovered(false)}
                >
                    {!videoSrc && (
                        <>
                            <button type="button" onClick={() => zoomBy(-ZOOM_STEP)} disabled={zoom <= ZOOM_MIN} aria-label="Zoom out"><MagnifyingGlassMinusIcon /></button>
                            <span className="pt-viewer-zoom-label">{Math.round(zoom * 100)}%</span>
                            <button type="button" onClick={() => zoomBy(ZOOM_STEP)} disabled={zoom >= ZOOM_MAX} aria-label="Zoom in"><MagnifyingGlassPlusIcon /></button>
                            <span className="pt-viewer-tools-sep" />
                        </>
                    )}
                    <button type="button" data-ro="" onClick={() => rotate(-90)} aria-label="Rotate left"><ArrowUturnLeftIcon /></button>
                    <button type="button" data-ro="" onClick={() => rotate(90)} aria-label="Rotate right"><ArrowUturnRightIcon /></button>
                    {showFullResControl && (
                        <>
                            <span className="pt-viewer-tools-sep" />
                            <button
                                type="button"
                                className={fullRes ? 'on' : undefined}
                                onClick={onToggleFullRes}
                                aria-pressed={fullRes}
                                aria-label={fullResLoading ? `Loading full resolution, ${fullResProgress}%` : 'Full resolution'}
                                title={fullRes ? (fullResLoading ? `Loading full resolution (${fullResProgress}%)` : 'Showing full resolution') : 'Load full resolution'}
                            >
                                {fullResLoading ? (
                                    <span className="pt-viewer-fr-loading">
                                        <svg viewBox="0 0 36 36" className="pt-viewer-fr-ring" aria-hidden="true">
                                            <circle cx="18" cy="18" r="16" fill="none" stroke="currentColor" strokeOpacity="0.25" strokeWidth="3" />
                                            <circle
                                                cx="18" cy="18" r="16" fill="none"
                                                stroke="currentColor" strokeWidth="3" strokeLinecap="round"
                                                strokeDasharray={100.53}
                                                strokeDashoffset={100.53 * (1 - fullResProgress / 100)}
                                                transform="rotate(-90 18 18)"
                                            />
                                        </svg>
                                        <span className="pt-viewer-fr-percent">{fullResProgress}%</span>
                                    </span>
                                ) : (
                                    <span className="pt-viewer-fr">FR</span>
                                )}
                            </button>
                        </>
                    )}
                </div>
                )}

                {info}
            </div>

            {strip && count > 1 && (
                <ViewerFilmstrip strip={strip} index={index} count={count} onPick={(i) => onStep(i - index)} />
            )}

            <div className="pt-viewer-bar">{bar}</div>
        </div>
    );
};

export default ViewerShell;
