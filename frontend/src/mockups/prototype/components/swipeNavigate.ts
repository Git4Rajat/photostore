/** Horizontal swipe between photos: the photo follows the finger, release snaps to the neighbour or springs back. */

/** Finger travel before the gesture picks an axis. */
export const AXIS_LOCK_PX = 8;
/** Release distance that commits, as a share of the stage width, capped so a wide desktop window stays easy. */
export const COMMIT_FRACTION = 0.25;
export const COMMIT_MAX_PX = 100;
/** A shorter flick still commits at this speed (px per ms)... */
export const FLICK_VELOCITY = 0.4;
/** ...once it has travelled at least this far. */
export const FLICK_MIN_PX = 30;
/** Past the first or last photo the drag resists: the photo moves this share of the finger. */
export const EDGE_RESISTANCE = 0.3;
/** Long enough to read as a glide, with an easing that decelerates gently into place. */
export const SLIDE_MS = 480;
/** Fast off the finger, then a long soft tail: the photo is cushioned into place. */
export const SLIDE_EASE = 'cubic-bezier(0.16, 1, 0.3, 1)';
/** A strip of black between neighbouring photos, as in the phone's own gallery. */
export const PAGE_GAP_PX = 24;

/** 'x' for a sideways drag, 'y' for a vertical one, null while the finger has barely moved. */
export const lockAxis = (dx: number, dy: number): 'x' | 'y' | null => {
    if (Math.max(Math.abs(dx), Math.abs(dy)) < AXIS_LOCK_PX) return null;
    return Math.abs(dx) > Math.abs(dy) ? 'x' : 'y';
};

/** Where the photo sits for a finger offset: 1:1, but resisted when there is no photo that way. */
export const dragOffset = (dx: number, canStep: boolean): number => (canStep ? dx : dx * EDGE_RESISTANCE);

/** Does letting go at `dx` (finger travel) after `dt` ms step to the neighbour? Only when there is one. */
export const commitsSwipe = (dx: number, dt: number, width: number, canStep: boolean): boolean => {
    if (!canStep) return false;
    const dist = Math.abs(dx);
    if (dist >= Math.min(width * COMMIT_FRACTION, COMMIT_MAX_PX)) return true;
    return dist >= FLICK_MIN_PX && dt > 0 && dist / dt >= FLICK_VELOCITY;
};

/** Under Reduce Motion the next photo fades in over this long instead of sliding. */
export const FADE_MS = 260;
