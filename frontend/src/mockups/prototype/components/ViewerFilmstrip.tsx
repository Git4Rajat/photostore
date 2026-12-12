import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

/** What the viewer's strip needs to draw a library of any size: only the thumbnails on screen are fetched. */
export interface ViewerStrip {
    /** The thumbnail for position `i`, or null while it is not known yet. */
    thumb: (i: number) => { src: string; style?: React.CSSProperties } | null;
    /** Placeholder colour classes for a position whose thumbnail is missing, as the grid shows. */
    swatch?: (i: number) => string;
    /** The month heading for position `i` ("October 2024"), or '' when it has no date. */
    label?: (i: number) => string;
    /** Called with the positions [start, end) near the screen, so the caller can fetch their thumbnails. */
    onWindow?: (start: number, end: number) => void;
}

/** A phone's strip tucks itself away this long after the last touch or scroll. */
export const FILM_TUCK_MS = 3000;
/** Tile size and gap per look, in px (the redesign's #filmstrip figures). */
export const FILM_METRICS = {
    desktop: { tile: 52, gap: 4 },
    open: { tile: 40, gap: 3 },
    tucked: { tile: 24, gap: 2 },
} as const;
const PAD = 24;
const FALLBACK_WIDTH = 480;
/** Tiles drawn beyond each edge, so a fast scroll does not show blanks. */
const OVERSCAN = 8;
/** Window reports are rounded to this many tiles, so a slow scroll does not refetch on every tile. */
const WINDOW_CHUNK = 12;

/** The range [start, end) of positions whose tiles overlap the scrolled strip. */
export const visibleRange = (scrollLeft: number, width: number, pitch: number, count: number, overscan = OVERSCAN, pad = PAD): [number, number] => {
    const first = Math.floor((scrollLeft - pad) / pitch) - overscan;
    const last = Math.ceil((scrollLeft + width - pad) / pitch) + overscan;
    return [Math.max(0, first), Math.min(count, Math.max(0, last))];
};

/** The position under the middle of the strip. */
export const centredIndex = (scrollLeft: number, width: number, pitch: number, count: number, pad = PAD): number => (
    Math.min(count - 1, Math.max(0, Math.floor((scrollLeft + width / 2 - pad) / pitch)))
);

/** The space before the first tile: the usual margin, or whatever centres the whole set when it fits the strip. */
export const leadingSpace = (count: number, pitch: number, gap: number, width: number): number => {
    const content = count * pitch - gap;
    return content + PAD * 2 <= width ? (width - content) / 2 : PAD;
};

const useIsPhone = (): boolean => {
    const query = '(max-width: 805px)';
    const read = () => typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia(query).matches;
    const [phone, setPhone] = useState(read);
    useEffect(() => {
        if (typeof window.matchMedia !== 'function') return undefined;
        const mq = window.matchMedia(query);
        const on = () => setPhone(mq.matches);
        on();
        mq.addEventListener?.('change', on);
        return () => mq.removeEventListener?.('change', on);
    }, []);
    return phone;
};

const reducedMotion = () => typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

/** The strip of thumbnails under the viewer's photo. Scrolls through every position, drawing only the ones on screen.
 *  Desktop: always out, 52 px tiles, month and position above. Phone: a thin line that opens on a tap and tucks
 *  back in by itself. Touches on it never reach the photo's swipe, tap or like gestures. */
export const ViewerFilmstrip: React.FC<{
    strip: ViewerStrip;
    index: number;
    count: number;
    /** Opens position `i` (tucks a phone's strip at once). */
    onPick: (i: number) => void;
}> = ({ strip, index, count, onPick }) => {
    const phone = useIsPhone();
    const [open, setOpen] = useState(false);
    const mode: keyof typeof FILM_METRICS = !phone ? 'desktop' : open ? 'open' : 'tucked';
    const { tile, gap } = FILM_METRICS[mode];
    const pitch = tile + gap;

    const scrollerRef = useRef<HTMLDivElement>(null);
    const [scrollLeft, setScrollLeft] = useState(0);
    const [width, setWidth] = useState(FALLBACK_WIDTH);
    // While the strip moves itself (following the photo) its scroll events are not the user's.
    const selfScrollUntilRef = useRef(0);
    const tuckTimerRef = useRef<number | null>(null);

    const pad = leadingSpace(count, pitch, gap, width);

    const clearTuck = () => {
        if (tuckTimerRef.current !== null) { window.clearTimeout(tuckTimerRef.current); tuckTimerRef.current = null; }
    };
    // Any touch, scroll or wheel on an open phone strip restarts the countdown to tuck.
    const touched = useCallback(() => {
        if (!phone) return;
        clearTuck();
        tuckTimerRef.current = window.setTimeout(() => { tuckTimerRef.current = null; setOpen(false); }, FILM_TUCK_MS);
    }, [phone]);
    useEffect(() => clearTuck, []);
    useEffect(() => { if (!phone) { clearTuck(); setOpen(false); } }, [phone]);
    useEffect(() => { if (open) touched(); else clearTuck(); }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

    useLayoutEffect(() => {
        const el = scrollerRef.current;
        if (!el) return undefined;
        const measure = () => setWidth(el.clientWidth || FALLBACK_WIDTH);
        measure();
        if (typeof ResizeObserver === 'undefined') return undefined;
        const observer = new ResizeObserver(measure);
        observer.observe(el);
        return () => observer.disconnect();
    }, []);

    // Keep the current photo centred: on a step (animated, unless motion is reduced) and when the look changes (at once).
    const lastCentredRef = useRef<{ index: number; pitch: number } | null>(null);
    useLayoutEffect(() => {
        const el = scrollerRef.current;
        if (!el) return;
        const left = Math.max(0, pad + index * pitch + tile / 2 - width / 2);
        const prev = lastCentredRef.current;
        lastCentredRef.current = { index, pitch };
        const animate = Boolean(prev) && prev!.pitch === pitch && prev!.index !== index && !reducedMotion();
        selfScrollUntilRef.current = Date.now() + (animate ? 700 : 100);
        if (animate && typeof el.scrollTo === 'function') el.scrollTo({ left, behavior: 'smooth' });
        else el.scrollLeft = left;
        setScrollLeft(left);
    }, [index, pitch, tile, width, pad]);

    const onScroll = () => {
        const el = scrollerRef.current;
        if (!el) return;
        setScrollLeft(el.scrollLeft);
        if (Date.now() > selfScrollUntilRef.current) touched();
    };

    // A mouse wheel turns the strip sideways.
    useEffect(() => {
        const el = scrollerRef.current;
        if (!el) return undefined;
        const onWheel = (e: WheelEvent) => {
            if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) { e.preventDefault(); el.scrollLeft += e.deltaY; }
            touched();
        };
        el.addEventListener('wheel', onWheel, { passive: false });
        return () => el.removeEventListener('wheel', onWheel);
    }, [touched]);

    const [start, end] = visibleRange(scrollLeft, width, pitch, count, OVERSCAN, pad);
    // Tell the caller which thumbnails are wanted, in coarse steps.
    const winStart = Math.floor(start / WINDOW_CHUNK) * WINDOW_CHUNK;
    const winEnd = Math.min(count, Math.ceil(end / WINDOW_CHUNK) * WINDOW_CHUNK);
    const onWindowRef = useRef(strip.onWindow);
    onWindowRef.current = strip.onWindow;
    useEffect(() => { onWindowRef.current?.(winStart, winEnd); }, [winStart, winEnd]);

    // The month and position follow the strip, not the photo, until a thumbnail is picked.
    // A strip that fits cannot scroll, so what it shows is the current photo.
    const fits = pad !== PAD || count * pitch - gap + PAD * 2 <= width;
    const shown = fits ? index : centredIndex(scrollLeft, width, pitch, count, pad);
    const showHead = !phone || open;
    const label = strip.label?.(shown) ?? '';
    const ratio = count > 1 ? shown / (count - 1) : 0;

    const tiles: React.ReactNode[] = [];
    for (let i = start; i < end; i += 1) {
        const image = strip.thumb(i);
        const current = i === index;
        tiles.push(
            <button
                key={i}
                type="button"
                className={`pt-film-tile${strip.swatch ? ` ${strip.swatch(i)}` : ''}${current ? ' cur' : ''}`}
                style={{ left: pad + i * pitch, width: tile, height: tile }}
                aria-label={`Photo ${i + 1} of ${count}`}
                aria-current={current ? 'true' : undefined}
                tabIndex={mode === 'tucked' ? -1 : 0}
                onClick={() => {
                    // A tucked strip only opens; an open one opens the photo and tucks.
                    if (mode === 'tucked') return; // the strip's own click opens it
                    if (phone) { setOpen(false); clearTuck(); }
                    onPick(i);
                }}
            >
                {image && <img src={image.src} alt="" draggable={false} loading="lazy" style={image.style} onError={(e) => { e.currentTarget.style.visibility = 'hidden'; }} />}
            </button>,
        );
    }

    return (
        <div
            className={`pt-viewer-film ${mode}`}
            role="group"
            aria-label="Photos in this library"
            onTouchStart={touched}
            onTouchMove={touched}
            onPointerDown={touched}
            onClick={() => { if (mode === 'tucked') setOpen(true); }}
        >
            {showHead && (
                <>
                    <div className="pt-film-pos">
                        <b>{label}</b>
                        <span>{(shown + 1).toLocaleString()} of {count.toLocaleString()}</span>
                    </div>
                    <div className="pt-film-bar" aria-hidden="true"><i style={{ left: `${ratio * 92}%` }} /></div>
                </>
            )}
            <div ref={scrollerRef} className="pt-film-scroll" onScroll={onScroll}>
                <div className="pt-film-track" style={{ width: Math.max(width, pad * 2 + count * pitch - gap), height: tile }}>{tiles}</div>
            </div>
        </div>
    );
};

export default ViewerFilmstrip;
