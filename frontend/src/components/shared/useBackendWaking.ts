import { useEffect, useSyncExternalStore } from 'react';
import { getBackendWakingSnapshot, subscribeBackendWaking, type WakingSnapshot } from '../../services/backendWaking';

export const useBackendWaking = (): WakingSnapshot =>
    useSyncExternalStore(subscribeBackendWaking, getBackendWakingSnapshot, getBackendWakingSnapshot);

/** True while a form that needs the server should hold its submit button. */
export const useServerStarting = (): boolean => {
    const { phase } = useBackendWaking();
    return phase === 'counting' || phase === 'overtime';
};

// Which screen is up. 'full' and 'auth' draw the notice themselves, so the floating card stays away;
// 'gallery' (the saved preview) only changes what the floating card says.
export type WakingSurface = 'full' | 'auth' | 'gallery';

const surfaces: WakingSurface[] = [];
const listeners = new Set<() => void>();
const changed = () => listeners.forEach((listener) => listener());
const subscribe = (listener: () => void) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
};
const current = (): WakingSurface | 'app' =>
    surfaces.includes('full') ? 'full' : surfaces.includes('auth') ? 'auth' : surfaces.includes('gallery') ? 'gallery' : 'app';

export const useClaimWakingSurface = (surface: WakingSurface): void => {
    useEffect(() => {
        surfaces.push(surface);
        changed();
        return () => {
            surfaces.splice(surfaces.indexOf(surface), 1);
            changed();
        };
    }, [surface]);
};

export const useCurrentWakingSurface = () => useSyncExternalStore(subscribe, current, current);
