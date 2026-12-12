import React, { useEffect, useMemo, useState } from 'react';
import { Menu, Spinner } from '../components/bits';
import { initialsFor, plural } from '../../../utils/format';
import * as library from '../../../services/libraryClient';
import { confirmDialog } from '../../../components/shared/dialogs';
import { PlatformCostCell } from '../components/LibraryCost';
import { LockGlyph, MoreGlyph, SearchGlyph } from '../components/RedesignIcons';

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
    // Libraries whose member list is open.
    const [openIds, setOpenIds] = useState<Set<string>>(new Set());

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
        if (stop) {
            const ok = await confirmDialog({
                title: `Stop ${label}?`,
                message: 'Members can still look at everything, but cannot add, change or delete. Nothing is removed, and you can resume it at any time.',
                confirmLabel: 'Stop library',
            });
            if (!ok) return;
        }
        setNotice('');
        setPending((p) => ({ ...p, [lib.libraryId]: stop ? 'Stopping…' : 'Resuming…' }));
        try {
            const suspension = await library.setLibraryStopped(lib.libraryId, stop, '');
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

    const toggleOpen = (id: string) => setOpenIds((prev) => {
        const next = new Set(prev);
        if (next.has(id)) next.delete(id); else next.add(id);
        return next;
    });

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
                <div className="pt-admin-search">
                    <SearchGlyph aria-hidden="true" />
                    <input
                        type="search"
                        placeholder="Search by library, owner or member email"
                        aria-label="Search libraries"
                        value={query}
                        onChange={(e) => setQuery(e.target.value)}
                    />
                </div>
            )}
            {libraries && visible.length === 0 && <p className="pt-page-sub">{query ? 'No libraries match.' : 'No libraries yet.'}</p>}

            {libraries && visible.length > 0 && (
                <div className="pt-al" role="list">
                    <div className="pt-al-head" aria-hidden="true"><span /><span>Library</span><span>Cost so far</span><span /></div>
                    {visible.map((lib) => {
                        const stopped = Boolean(lib.suspension);
                        const open = openIds.has(lib.libraryId);
                        const name = lib.name || 'Untitled library';
                        const owner = lib.ownerEmail || lib.ownerUserId;
                        const reason = typeof lib.suspension?.reason === 'string' ? lib.suspension.reason.trim() : '';
                        const sub = stopped
                            ? `${owner} · stopped${lib.suspension?.suspendedAt ? ` on ${shortDate(lib.suspension.suspendedAt)}` : ''}`
                            : `${owner}${lib.createdAt ? ` · created ${shortDate(lib.createdAt)}` : ''}`;
                        const own = ownIds.has(lib.libraryId);
                        const busy = pending[lib.libraryId];
                        const toggleStop = () => void setStopped(lib, !stopped);
                        return (
                            <div key={lib.libraryId} role="listitem" className={`pt-al-row${stopped ? ' stopped' : ''}`}>
                                <span className="pt-al-av" aria-hidden="true">{initialsFor(name === 'Untitled library' ? owner : name)}</span>
                                <button type="button" className="pt-al-name" aria-expanded={open} aria-label={`${name}, ${open ? 'hide' : 'show'} members`} onClick={() => toggleOpen(lib.libraryId)}>
                                    <b>{name}{stopped && <span className="pt-al-pill"><LockGlyph aria-hidden="true" />Stopped</span>}</b>
                                    <span>{sub}</span>
                                    {stopped && reason && <span>{reason.replace(/[.!?]*$/, '')}.</span>}
                                </button>
                                <div className="pt-al-cost"><PlatformCostCell libraryId={lib.libraryId} /></div>
                                <div className="pt-al-act">
                                    {busy ? <Spinner label={busy} center={false} /> : !own && (
                                        <>
                                            <button type="button" className="btn btn-sm pt-al-btn" onClick={toggleStop}>{stopped ? 'Resume' : 'Stop…'}</button>
                                            <Menu
                                                align="right"
                                                className="pt-al-more"
                                                renderTrigger={(toggle) => (
                                                    <button type="button" className="btn btn-icon btn-sm" aria-label={`Actions for ${name}`} onClick={toggle}><MoreGlyph aria-hidden="true" /></button>
                                                )}
                                            >
                                                {(close) => (
                                                    <div className="pt-more-menu">
                                                        <button type="button" onClick={() => { close(); toggleStop(); }}>{stopped ? 'Resume library' : 'Stop library…'}</button>
                                                        <button type="button" onClick={() => { close(); toggleOpen(lib.libraryId); }}>{open ? 'Hide members' : 'View members'}</button>
                                                    </div>
                                                )}
                                            </Menu>
                                        </>
                                    )}
                                </div>
                                {open && (
                                    <div className="pt-al-members">
                                        {lib.members.length === 0 && <div><b>No members</b></div>}
                                        {lib.members.map((m) => (
                                            <div key={m.userId}>
                                                <b>{m.email || m.userId}</b>
                                                <span>{m.isOwner ? 'Owner · ' : ''}{m.joinedAt ? `joined ${shortDate(m.joinedAt)}` : 'member'}</span>
                                            </div>
                                        ))}
                                    </div>
                                )}
                            </div>
                        );
                    })}
                </div>
            )}
        </div>
    );
};

export default AdminPage;
