import { useSyncExternalStore } from 'react';

/**
 * Read-only state of a library the administrator has stopped. Actions that change anything carry
 * `data-ro`; while the library is stopped they dim, say why on hover and on tap, and do nothing.
 * The server refuses the same changes (423), so this is the courtesy layer, not the lock.
 */
export const READ_ONLY_MESSAGE = 'Read-only for now. The administrator stopped this library.';

let stopped = false;
const listeners = new Set<() => void>();

export const isReadOnly = (): boolean => stopped;

export const setReadOnly = (next: boolean): void => {
    if (stopped === next) return;
    stopped = next;
    listeners.forEach((fn) => fn());
};

const subscribe = (fn: () => void) => {
    listeners.add(fn);
    return () => { listeners.delete(fn); };
};

export const useReadOnly = (): boolean => useSyncExternalStore(subscribe, isReadOnly, isReadOnly);

/** Spread on any control that changes the library: `<button {...RO} …>`. */
export const RO = { 'data-ro': '' } as const;

