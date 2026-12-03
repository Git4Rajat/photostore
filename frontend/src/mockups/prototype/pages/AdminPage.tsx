import React, { useEffect, useMemo, useState } from 'react';
import { Avatar, Spinner } from '../components/bits';
import { initialsFor, plural } from '../../../utils/format';
import * as library from '../../../services/libraryClient';
import { confirmDialog, promptDialog } from '../../../components/shared/dialogs';
import { PlatformLibraryCost } from '../components/LibraryCost';

const shortDate = (seconds: number): string => (
    seconds ? new Date(seconds * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }) : ''
);

/** Account-menu entry, shown only to the deployment's owner account. */
export const PlatformAdminMenuItem: React.FC<{ onOpen: () => void }> = ({ onOpen }) => {
    const [admin, setAdmin] = useState(false);
    useEffect(() => {
        let live = true;
        library.getMine()
            .then((mine) => { if (live) setAdmin(Boolean(mine.isPlatformAdmin)); })
            .catch(() => { /* no entry on a failed lookup */ });
        return () => { live = false; };
    }, []);
    return admin ? <button type="button" onClick={onOpen}>All libraries</button> : null;
};

/** Platform admin: every library on this deployment, who owns it and who is in it. */
const AdminPage: React.FC = () => {
    const [libraries, setLibraries] = useState<library.PlatformLibrary[] | null>(null);
    const [error, setError] = useState('');
    const [query, setQuery] = useState('');
    // Libraries the admin belongs to: stopping one would lock the admin out too, so it has no Stop.
    const [ownIds, setOwnIds] = useState<Set<string>>(new Set());
    // libraryId -> 'Stopping…' / 'Resuming…' while a request is in flight; the outcome replaces it.
    const [pending, setPending] = useState<Record<string, string>>({});
    const [notice, setNotice] = useState('');

    useEffect(() => {
        let live = true;
        library.getPlatformLibraries()
            .then((rows) => { if (live) setLibraries(rows); })
            .catch((err) => { if (live) setError(err instanceof Error ? err.message : 'Could not load libraries.'); });
        library.getMine()
            .then((mine) => { if (live) setOwnIds(new Set((mine.libraries ?? []).map((l) => l.libraryId))); })
            .catch(() => { /* the server still refuses stopping your own library */ });
        return () => { live = false; };
    }, []);

    const setStopped = async (lib: library.PlatformLibrary, stop: boolean) => {
        const label = lib.name || 'Untitled library';
        let reason = '';
        if (stop) {
            const answer = await promptDialog({
                title: `Stop “${label}”?`,
                message: 'Its members can still sign in and look at photos at preview size. Uploads, downloads, deletes, clean, '
                    + 'and changes to albums and people are refused, and its share links show as unavailable, until you resume it.',
                label: 'Note for your records (members don’t see it)',
                placeholder: 'Optional',
                confirmLabel: 'Stop library',
            });
            if (answer === null) return;
            reason = answer.trim();
        } else {
            const ok = await confirmDialog({
                title: `Resume “${label}”?`,
                message: 'Its members get full access again, and its share links work again.',
                confirmLabel: 'Resume library',
            });
            if (!ok) return;
        }
        setNotice('');
        setPending((p) => ({ ...p, [lib.libraryId]: stop ? 'Stopping…' : 'Resuming…' }));
        try {
            const suspension = await library.setLibraryStopped(lib.libraryId, stop, reason);
            setLibraries((rows) => (rows ?? []).map((row) => (row.libraryId === lib.libraryId ? { ...row, suspension } : row)));
            setNotice(stop ? `Stopped “${label}”. It takes effect within about 15 seconds.` : `Resumed “${label}”.`);
        } catch (err) {
            setNotice(err instanceof Error ? err.message : 'Something went wrong.');
        } finally {
            setPending((p) => {
                const next = { ...p };
                delete next[lib.libraryId];
                return next;
            });
        }
    };

    const visible = useMemo(() => {
        const q = query.trim().toLowerCase();
        const rows = [...(libraries ?? [])].sort((a, b) => a.ownerEmail.localeCompare(b.ownerEmail) || a.name.localeCompare(b.name));
        if (!q) return rows;
        return rows.filter((lib) => [lib.name, lib.libraryId, lib.ownerEmail, ...lib.members.map((m) => m.email)]
            .some((value) => value.toLowerCase().includes(q)));
    }, [libraries, query]);

    const owners = new Set((libraries ?? []).map((lib) => lib.ownerUserId)).size;
    const stoppedCount = (libraries ?? []).filter((lib) => lib.suspension).length;

    return (
        <div className="pt-library">
            <div className="pt-toolbar">
                <div>
                    <h1 className="pt-page-title">All libraries</h1>
                    {libraries && <p className="pt-page-sub">{libraries.length} {libraries.length === 1 ? 'library' : 'libraries'} · {plural(owners, 'owner')}{stoppedCount ? ` · ${stoppedCount} stopped` : ''}</p>}
                </div>
            </div>

            {error && <p className="pt-page-sub" role="alert">{error}</p>}
            {notice && <p className="pt-page-sub" role="status">{notice}</p>}
            {!libraries && !error && <Spinner label="Loading libraries…" center={false} />}

            {libraries && libraries.length > 0 && (
                <input
                    type="search"
                    className="pt-verify-input pt-admin-search"
                    placeholder="Search by library, owner or member email"
                    aria-label="Search libraries"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                />
            )}
            {libraries && visible.length === 0 && <p className="pt-page-sub">{query ? 'No libraries match.' : 'No libraries yet.'}</p>}

            {visible.map((lib) => (
                <section key={lib.libraryId} aria-label={lib.name || lib.libraryId}>
                    <div className="pt-admin-head">
                        <h2 className="pt-section-label">
                            {lib.name || 'Untitled library'}
                            {lib.suspension && <span className="member-badge pt-admin-stopped">Stopped</span>}
                            <small className="pt-admin-meta"> · {lib.ownerEmail || lib.ownerUserId}{lib.createdAt ? ` · created ${shortDate(lib.createdAt)}` : ''} · <PlatformLibraryCost libraryId={lib.libraryId} /></small>
                        </h2>
                        {pending[lib.libraryId] ? (
                            <Spinner label={pending[lib.libraryId]} center={false} />
                        ) : !ownIds.has(lib.libraryId) && (
                            <button
                                type="button"
                                className={`btn btn-sm ${lib.suspension ? 'btn-primary' : 'btn-danger'}`}
                                onClick={() => void setStopped(lib, !lib.suspension)}
                            >
                                {lib.suspension ? 'Resume' : 'Stop'}
                            </button>
                        )}
                    </div>
                    {lib.suspension && (
                        <p className="pt-admin-meta pt-admin-stopped-note">
                            Stopped {shortDate(lib.suspension.suspendedAt)}{lib.suspension.reason ? ` · ${lib.suspension.reason}` : ''}
                        </p>
                    )}
                    <div className="pt-list">
                        {lib.members.length === 0 && <div className="member-row"><span className="member-meta"><span>No members</span></span></div>}
                        {lib.members.map((m) => (
                            <div key={m.userId} className="member-row">
                                <Avatar initials={initialsFor(m.email || m.userId)} />
                                <span className="member-meta">
                                    <b>{m.email || m.userId}</b>
                                    <span>{m.joinedAt ? `Joined ${shortDate(m.joinedAt)}` : 'Member'}</span>
                                </span>
                                {m.isOwner && <span className="member-badge owner">Owner</span>}
                            </div>
                        ))}
                    </div>
                </section>
            ))}
        </div>
    );
};

export default AdminPage;
