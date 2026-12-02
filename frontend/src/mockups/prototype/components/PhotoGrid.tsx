import React from 'react';
import { CheckGlyph as CheckIcon, VideoGlyph as VideoIcon, HeartGlyph as HeartIcon, StarGlyph as StarIcon } from './RedesignIcons';
import { isVideoFilename, useStore } from '../store';
import { tileImage, usePhotoThumbnails, useRecoveringImage, useTileSizes } from '../media';
import { useDragSelect } from '../../../services/useDragSelect';
import { perf } from '../../../services/perf';
import { captureWallClock } from '../../../utils/captureDate';
import type { Photo } from '../types';

const DAY_FORMAT = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'long', year: 'numeric' });

/** The Live Photo mark: concentric rings, top-left on the tile. */
export const LiveMark: React.FC = () => (
    <svg className="pt-tile-live" viewBox="0 0 24 24" role="img" aria-label="Live Photo">
        <circle cx="12" cy="12" r="2.6" />
        <circle cx="12" cy="12" r="5.6" />
        <circle cx="12" cy="12" r="8.6" strokeDasharray="1.6 2.4" />
    </svg>
);

const MONTH_FORMAT = new Intl.DateTimeFormat(undefined, { month: 'long', year: 'numeric' });

/** How coarsely a grid's headings group its photos. */
export type HeadingGrain = 'day' | 'month' | 'year';

/** The heading a photo sits under: its capture day, month or year, or "Undated". */
export const groupHeading = (photo: Photo, grain: HeadingGrain = 'day'): string => {
    const day = captureWallClock(photo.captureDate ?? null);
    if (!day) return 'Undated';
    if (grain === 'year') return String(day.getFullYear());
    return (grain === 'month' ? MONTH_FORMAT : DAY_FORMAT).format(day);
};

/** The day heading a photo sits under: its capture day, or "Undated". */
export const dayHeading = (photo: Photo): string => groupHeading(photo, 'day');

// Tile rotation and the thumbnail/grid-image srcset are worked out by
// tileImage (media.ts). No down-scale is needed for a 90/270 turn: the img is
// forced to a square via object-fit: cover (see .pt-tile-img), so it keeps the
// same square footprint.

// Thumbnail URLs are now attempted directly (see usePhotoThumbnails/media.ts)
// without the backend confirming the blob exists first, so a just-uploaded
// photo's thumbnail URL can 404 while it's still generating. Hides itself on
// load failure so the tile's own swatch background (mock-swatch, see the
// parent div below) shows through instead of a broken-image icon -- keyed by
// `src` so a later render with a corrected/ready URL gets a fresh attempt.
// A URL whose token expired is re-signed and retried once first (useRecoveringImage).
export const TileThumbnail: React.FC<{ src: string; srcSet?: string; sizes?: string; alt: string; style?: React.CSSProperties; className?: string }> = ({ src, srcSet, sizes, alt, style, className }) => {
    const image = useRecoveringImage(src, srcSet);
    if (image.broken) return null;
    return (
        <img
            className={className || 'pt-tile-img'}
            src={image.src}
            srcSet={image.srcSet}
            sizes={image.srcSet ? sizes : undefined}
            alt={alt}
            loading="lazy"
            draggable={false}
            style={image.pending ? { ...style, visibility: 'hidden' } : style}
            onLoad={(event) => {
                const rect = event.currentTarget.getBoundingClientRect();
                if (document.visibilityState === 'visible' && rect.width > 0 && rect.height > 0
                    && rect.bottom > 0 && rect.right > 0 && rect.top < window.innerHeight && rect.left < window.innerWidth) {
                    perf.recordFirstGalleryPhoto();
                }
            }}
            onError={image.onError}
        />
    );
};

/**
 * Selection-aware photo grid. Clicking a tile opens the viewer; the corner
 * checkbox toggles selection (which surfaces the command bar). Rating and like
 * state show as small overlays.
 */
const PhotoGrid: React.FC<{ photos: Photo[]; emptyHint?: string; gridRef?: React.RefObject<HTMLDivElement>; extendable?: boolean; dayHeadings?: boolean; headingGrain?: HeadingGrain }> = ({ photos, emptyHint, extendable, dayHeadings, headingGrain = 'day' }) => {
    const { selection, toggleSelect, selectMany, openViewer, selectMode, setSelectMode } = useStore();
    const thumbs = usePhotoThumbnails(photos);
    const [lastSelected, setLastSelected] = React.useState<number | null>(null);
    // Drag origin is a ref, not state: mouseenter fires as the pointer moves and
    // must read the current origin synchronously. Reading it from state raced the
    // setState re-render, so a fast sweep saw a stale `null` and selected nothing.
    const dragStartRef = React.useRef<number | null>(null);
    const draggedRef = React.useRef(false);
    // Selection as it was *before this drag gesture started*. Each mouseenter
    // merges this frozen snapshot with the current origin..pointer range --
    // not the live `selection`, which would only ever grow: reversing the
    // drag back toward the origin recomputes a smaller range, and merging
    // against the live (already-grown) selection kept every tile the sweep
    // had passed over, so dragging back over already-selected tiles could
    // never deselect them.
    const preDragSelectionRef = React.useRef<string[]>([]);
    const gridRef = React.useRef<HTMLDivElement>(null);
    // Long-press on touch devices enters/toggles selection without opening the
    // viewer; a short tap still opens it. `longPressedRef` suppresses the click
    // that fires right after a long-press so the viewer doesn't pop open.
    const longPressTimer = React.useRef<number | null>(null);
    const longPressedRef = React.useRef(false);
    const clearLongPress = () => {
        if (longPressTimer.current !== null) {
            window.clearTimeout(longPressTimer.current);
            longPressTimer.current = null;
        }
    };

    // Mirrors `selection` synchronously so a touch drag-select gesture (which
    // fires several setSelected calls before React commits a re-render) always
    // reads the up-to-date set instead of a stale closure -- same hazard the
    // mouse sweep above works around with dragStartRef.
    const selectionRef = React.useRef<string[]>(selection);
    React.useEffect(() => {
        selectionRef.current = selection;
    }, [selection]);

    // Press-and-drag multi-select anchored to each tile's checkbox, for touch --
    // the mouse sweep above (mousedown + mouseenter) has no touch equivalent.
    const touchDragSelect = useDragSelect({
        isSelected: (id) => selectionRef.current.includes(id),
        setSelected: (id, isOn) => {
            const cur = selectionRef.current;
            if (cur.includes(id) === isOn) return;
            const next = isOn ? [...cur, id] : cur.filter((x) => x !== id);
            selectionRef.current = next;
            selectMany(next);
        },
    });

    const tileSizes = useTileSizes(gridRef, photos[0]?.id);

    if (!photos.length) {
        // An empty hint means the page shows its own message.
        return emptyHint === '' ? null : <p className="pt-grid-empty">{emptyHint ?? 'Nothing here yet.'}</p>;
    }

    const ids = photos.map((p) => p.id);

    const handleCheckClick = (e: React.MouseEvent, i: number) => {
        e.stopPropagation();
        if (e.shiftKey && lastSelected !== null) {
            const start = Math.min(lastSelected, i);
            const end = Math.max(lastSelected, i);
            const rangeIds = ids.slice(start, end + 1);
            selectMany(Array.from(new Set([...selection, ...rangeIds])));
        } else {
            toggleSelect(ids[i]);
        }
        setLastSelected(i);
    };

    const handleMouseDown = (i: number) => {
        // Mouse sweep-select only inside select mode, so an ordinary click never
        // begins a selection.
        if (!selectMode) return;
        dragStartRef.current = i;
        draggedRef.current = false;
        preDragSelectionRef.current = selection;
    };

    const handleMouseEnter = (i: number) => {
        const origin = dragStartRef.current;
        if (origin === null || origin === i) return;
        draggedRef.current = true;
        const start = Math.min(origin, i);
        const end = Math.max(origin, i);
        // Recompute the whole origin..current range each move, merged with the
        // pre-drag snapshot (not the live selection) so shrinking the range
        // back toward the origin actually drops the tiles it no longer covers.
        // lastSelected anchors a later shift-click.
        selectMany(Array.from(new Set([...preDragSelectionRef.current, ...ids.slice(start, end + 1)])));
        setLastSelected(i);
    };

    const handleMouseUp = () => {
        dragStartRef.current = null;
    };

    return (
        <div
            className={`pt-grid${selectMode ? ' select-mode' : ''}`}
            ref={gridRef}
            onMouseUp={handleMouseUp}
            onMouseLeave={handleMouseUp}
        >
            {photos.map((photo, i) => {
                const selected = selection.includes(photo.id);
                const image = tileImage(photo, thumbs[photo.filename]);
                // A heading spans the whole row whenever the capture day changes,
                // so the grid reads as days rather than one undivided wall.
                const heading = dayHeadings ? groupHeading(photo, headingGrain) : null;
                const showHeading = heading !== null && (i === 0 || groupHeading(photos[i - 1], headingGrain) !== heading);
                return (
                    <React.Fragment key={photo.id}>
                    {showHeading && <h2 className="pt-day-heading">{heading}</h2>}
                    {showHeading && heading === 'Undated' && (
                        <p className="pt-day-hint">These photos carry no date. Select them and choose Set date to place them in time.</p>
                    )}
                    <div
                        className={`pt-tile mock-swatch ${photo.swatch}${selected ? ' selected' : ''}`}
                        role="button"
                        tabIndex={0}
                        data-photo-id={photo.id}
                        data-tile-id={photo.id}
                        onClick={() => {
                            // Suppress the click that follows a long-press or a
                            // drag-select so it doesn't also open the viewer.
                            if (longPressedRef.current || draggedRef.current) {
                                longPressedRef.current = false;
                                draggedRef.current = false;
                                return;
                            }
                            // In select mode a tap toggles selection instead of
                            // opening the viewer (iOS Photos behaviour).
                            if (selectMode) {
                                toggleSelect(ids[i]);
                                setLastSelected(i);
                                return;
                            }
                            openViewer(ids, i, { extendable });
                        }}
                        onKeyDown={(e) => {
                            if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault();
                                if (selectMode) { toggleSelect(ids[i]); setLastSelected(i); }
                                else openViewer(ids, i, { extendable });
                            }
                        }}
                        onMouseDown={() => handleMouseDown(i)}
                        onMouseEnter={() => handleMouseEnter(i)}
                        onTouchStart={() => {
                            longPressedRef.current = false;
                            clearLongPress();
                            // Long-press enters select mode (if not already) and
                            // selects this tile -- a deliberate hold, so scrolling
                            // (which cancels the timer via onTouchMove) can't trip it.
                            longPressTimer.current = window.setTimeout(() => {
                                longPressedRef.current = true;
                                if (!selectMode) setSelectMode(true);
                                toggleSelect(ids[i]);
                                setLastSelected(i);
                            }, 400);
                        }}
                        onTouchMove={clearLongPress}
                        onTouchEnd={clearLongPress}
                    >
                        {image && (
                            <TileThumbnail
                                key={image.src}
                                src={image.src}
                                srcSet={image.srcSet}
                                sizes={tileSizes}
                                alt={photo.filename}
                                style={image.style}
                            />
                        )}
                        {/* Small marks in the corners, as the redesign has them, instead of
                            a play circle over the middle of the picture. */}
                        {photo.liveClip && <LiveMark />}
                        {isVideoFilename(photo.filename) && <span className="pt-tile-video" aria-label="Video"><VideoIcon /></span>}
                        <button
                            type="button"
                            className={`pt-tile-check${selected ? ' on' : ''}`}
                            aria-label={selected ? 'Deselect' : 'Select'}
                            aria-pressed={selected}
                            onClick={(e) => handleCheckClick(e, i)}
                            // The tile's own onTouchStart (below) starts a
                            // long-press timer on any touch, including this
                            // button; stop it here so pressing the checkbox
                            // to start a drag doesn't also toggle via long-press.
                            onTouchStart={(e) => e.stopPropagation()}
                            {...touchDragSelect}
                        >
                            <CheckIcon />
                        </button>
                        <span className="pt-tile-badges" aria-hidden="true">
                            {photo.liked && <HeartIcon className="liked" fill="currentColor" />}
                            {photo.rating > 0 && (
                                <span className="rating">
                                    <StarIcon fill="currentColor" /> {photo.rating}
                                </span>
                            )}
                        </span>
                    </div>
                    </React.Fragment>
                );
            })}
        </div>
    );
};

export default PhotoGrid;
