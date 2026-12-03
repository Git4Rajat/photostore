import React, { useEffect } from 'react';
import * as library from '../../../services/libraryClient';
import { setReadOnly, useReadOnly } from '../readOnlyState';
import { LockGlyph } from './RedesignIcons';

/** Tells members the administrator has stopped the active library, and turns the app read-only. */
export const SuspendedBanner: React.FC = () => {
    const stopped = useReadOnly();
    useEffect(() => {
        let live = true;
        library.getMine()
            .then((mine) => { if (live) setReadOnly(Boolean(mine.suspendedAt)); })
            .catch(() => { /* no banner on a failed lookup; the server still refuses changes */ });
        return () => { live = false; setReadOnly(false); };
    }, []);
    if (!stopped) return null;
    return (
        <div className="pt-suspended-banner" role="status">
            <LockGlyph className="toolbar-icon" aria-hidden="true" />
            <span>
                <b>Read-only for now.</b> The administrator stopped this library. You can still browse and
                view photos; uploads, downloads and changes are turned off.
            </span>
        </div>
    );
};

export default SuspendedBanner;
