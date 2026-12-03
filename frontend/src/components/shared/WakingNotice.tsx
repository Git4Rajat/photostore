import React, { useSyncExternalStore } from 'react';
import { getBackendWakingSnapshot, subscribeBackendWaking } from '../../services/backendWaking';

// Small floating notice shown while a sleeping backend app is starting up
// (scale-from-zero takes up to ~40 s). Pending requests never fail in that
// window, so without this the UI just looks frozen.
const WakingNotice: React.FC = () => {
    const waking = useSyncExternalStore(subscribeBackendWaking, getBackendWakingSnapshot, () => false);
    if (!waking) {
        return null;
    }
    return (
        <div className="waking-notice" role="status" aria-live="polite">
            <span className="waking-notice__spinner" aria-hidden="true" />
            <span>
                <strong>Waking up the server…</strong>
                <span className="waking-notice__hint"> It was idle, this can take up to a minute.</span>
            </span>
        </div>
    );
};

export default WakingNotice;
