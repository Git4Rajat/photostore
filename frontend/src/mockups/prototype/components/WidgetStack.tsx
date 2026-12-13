import React, { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { CheckGlyph, ChevGlyph } from './RedesignIcons';
import { IconButton } from '../../../components/ui/Button';
import { plural } from '../../../utils/format';

// Live or just-finished activities (upload, photo processing, ...) share one stack at the bottom of the
// screen. Toasts are not part of it. Collapsed: the newest card in front with older ones peeking behind it
// and a count badge. Expanded: every card in full, newest on top, with a header.

/** Cards beyond this many are folded away behind the front ones. */
export const MAX_VISIBLE_LAYERS = 3;
export const STACK_HEIGHT_VAR = '--pt-stack-h';

interface Entry { at: number; finished: boolean; dismiss: () => void }

interface StackApi {
    host: HTMLElement | null;
    rankOf: (id: string) => number;
    open: boolean;
    /** Several widgets all folded read as one "N running" line instead of a stack. */
    summary: boolean;
    isFolded: (id: string) => boolean;
    toggleFold: (id: string) => void;
    register: (id: string, entry: Omit<Entry, 'at'>) => void;
    unregister: (id: string) => void;
}

const StackContext = createContext<StackApi | null>(null);

/**
 * `selecting`: the photo selection bar is up. Running widgets then fold by themselves, so the bar and the
 * photos have the room; tapping the folded line opens the card again (dimming the photos, never covering the bar).
 * Outside selection a card is open unless folded by hand, and that choice is kept until the activity finishes.
 */
export const WidgetStackProvider: React.FC<{ children?: React.ReactNode; selecting?: boolean }> = ({ children, selecting = false }) => {
    const [manual, setManual] = useState<ReadonlySet<string>>(new Set());
    const [selOpen, setSelOpen] = useState<ReadonlySet<string>>(new Set());
    const [entries, setEntries] = useState<Record<string, Entry>>({});
    const [expanded, setExpanded] = useState(false);
    const [layers, setLayers] = useState<HTMLElement | null>(null);
    const hostRef = useRef<HTMLDivElement | null>(null);
    const counter = useRef(0);

    const register = useCallback((id: string, entry: Omit<Entry, 'at'>) => {
        setEntries((previous) => {
            const existing = previous[id];
            // A manual fold lasts until the activity finishes.
            if (existing && existing.finished !== entry.finished) setManual((m) => { if (!m.has(id)) return m; const n = new Set(m); n.delete(id); return n; });
            if (existing && existing.finished === entry.finished && existing.dismiss === entry.dismiss) return previous;
            return { ...previous, [id]: { ...entry, at: existing ? existing.at : ++counter.current } };
        });
    }, []);
    const unregister = useCallback((id: string) => {
        setManual((m) => { if (!m.has(id)) return m; const n = new Set(m); n.delete(id); return n; });
        setSelOpen((m) => { if (!m.has(id)) return m; const n = new Set(m); n.delete(id); return n; });
        setEntries((previous) => {
            if (!(id in previous)) return previous;
            const next = { ...previous };
            delete next[id];
            return next;
        });
    }, []);

    const ids = useMemo(() => Object.keys(entries).sort((a, b) => entries[b].at - entries[a].at), [entries]);
    const count = ids.length;
    const stacked = count > 1;
    const open = expanded && stacked;
    // Leaving selection puts every card back the way it was before.
    useEffect(() => { if (!selecting) setSelOpen((m) => (m.size ? new Set() : m)); }, [selecting]);
    const isFolded = useCallback((id: string) => (selecting ? !selOpen.has(id) : manual.has(id)), [selecting, selOpen, manual]);
    const toggleFold = useCallback((id: string) => {
        const flip = (m: ReadonlySet<string>) => { const n = new Set(m); if (n.has(id)) n.delete(id); else n.add(id); return n; };
        if (selecting) setSelOpen(flip); else setManual(flip);
    }, [selecting]);
    const summary = stacked && !(expanded && stacked) && ids.every(isFolded);
    const unfoldAll = () => { if (selecting) setSelOpen(new Set(ids)); else setManual(new Set()); };
    const dimming = selecting && count > 0 && ids.some((id) => !isFolded(id));
    const finishedCount = ids.filter((id) => entries[id].finished).length;

    // Going back to one card drops the stack; the next time several are there it starts folded.
    useEffect(() => { if (!stacked) setExpanded(false); }, [stacked]);

    // Toasts and the floating buttons read the stack's height from the page.
    useEffect(() => {
        const root = document.documentElement;
        const host = hostRef.current;
        if (!host || count === 0) { root.style.removeProperty(STACK_HEIGHT_VAR); return undefined; }
        const publish = () => root.style.setProperty(STACK_HEIGHT_VAR, `${Math.round(host.getBoundingClientRect().height)}px`);
        publish();
        const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(publish);
        observer?.observe(host);
        return () => { observer?.disconnect(); root.style.removeProperty(STACK_HEIGHT_VAR); };
    }, [count]);

    useEffect(() => {
        if (!open) return undefined;
        const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') setExpanded(false); };
        document.addEventListener('keydown', onKey);
        return () => document.removeEventListener('keydown', onKey);
    }, [open]);

    const rankOf = useCallback((id: string) => Math.max(0, ids.indexOf(id)), [ids]);
    const api = useMemo<StackApi>(() => ({ host: layers, rankOf, open, summary, isFolded, toggleFold, register, unregister }), [layers, rankOf, open, summary, isFolded, toggleFold, register, unregister]);

    const clearAll = () => { ids.forEach((id) => { if (entries[id].finished) entries[id].dismiss(); }); };
    // A tap on a folded stack opens it instead of reaching the card's own buttons.
    // The cards are portalled in, so this listens on the element itself rather than through React.
    useEffect(() => {
        const host = hostRef.current;
        if (!host || open || !stacked || summary) return undefined;
        const unfold = (event: Event) => {
            event.stopPropagation();
            event.preventDefault();
            setExpanded(true);
        };
        host.addEventListener('click', unfold, true);
        return () => host.removeEventListener('click', unfold, true);
    }, [open, stacked, summary]);
    const peek = stacked && !open ? Math.min(count, MAX_VISIBLE_LAYERS) - 1 : 0;

    return (
        <StackContext.Provider value={api}>
            {children}
            {open ? <div className="wstk-scrim" onClick={() => setExpanded(false)} aria-hidden="true" /> : null}
            {dimming && !open ? <div className="wstk-scrim sel" onClick={() => setSelOpen(new Set())} aria-hidden="true" /> : null}
            <div
                ref={hostRef}
                className={`wstk${stacked && !summary ? (open ? ' open' : ' col') : ''}${selecting ? ' sel' : ''}`}
                hidden={count === 0}
                style={peek ? { paddingTop: (peek === 1 ? 18 : 36) + 14 } : undefined}
                role="group"
                aria-label={stacked ? `${plural(count, 'activity')}${open ? '' : ', tap to show all'}` : undefined}
            >
                {open ? (
                    <div className="wh">
                        <b>{count} activities</b>
                        <button type="button" className="up-link" onClick={clearAll} disabled={finishedCount === 0}>Clear all</button>
                        <IconButton label="Collapse" variant="link" size="sm" onClick={() => setExpanded(false)}>
                            <ChevGlyph style={{ transform: 'rotate(90deg)' }} aria-hidden="true" />
                        </IconButton>
                    </div>
                ) : null}
                {summary ? (
                    <button type="button" className="wpill" onClick={unfoldAll} aria-label={`${count} running. Show`}>
                        <span className="ui"><span className="pd-spin" aria-hidden="true" /></span>
                        <b>{finishedCount === count ? `${count} done` : `${count} running`}</b>
                        <span className="wf"><ChevGlyph className="i" style={{ transform: 'rotate(-90deg)' }} aria-hidden="true" /></span>
                    </button>
                ) : null}
                <div className="wstk-layers" ref={setLayers} />
                {stacked && !summary && !open ? <span className="wcnt" aria-hidden="true">{count}</span> : null}
            </div>
        </StackContext.Provider>
    );
};

interface StackWidgetProps {
    /** Stable per activity. */
    id: string;
    /** Done and only waiting to be dismissed: "Clear all" removes it and nothing else. */
    finished?: boolean;
    /** Removes the card; called by "Clear all" when it is finished. */
    onDismiss?: () => void;
    /** Shown on the folded one-line form. */
    title: string;
    /** Progress for the folded line, 0 to 100. */
    percent?: number | null;
    /**
     * A card with a fold button of its own passes a function and draws the button where it belongs; the
     * stack then adds none. `fold` is null outside a stack.
     */
    children: React.ReactNode | ((fold: (() => void) | null) => React.ReactNode);
}

/** Puts a card into the shared stack. Without a stack around it (as in the unit tests) the card renders where it is. */
export const StackWidget: React.FC<StackWidgetProps> = ({ id, finished = false, onDismiss, title, percent = null, children }) => {
    const stack = useContext(StackContext);
    const dismissRef = useRef(onDismiss);
    dismissRef.current = onDismiss;
    const dismiss = useCallback(() => dismissRef.current?.(), []);
    const register = stack?.register;
    const unregister = stack?.unregister;

    useLayoutEffect(() => { register?.(id, { finished, dismiss }); }, [register, id, finished, dismiss]);
    useLayoutEffect(() => () => unregister?.(id), [unregister, id]);

    if (!stack) return <>{typeof children === 'function' ? children(null) : children}</>;
    if (!stack.host || stack.summary) return null;
    const folded = stack.isFolded(id);
    const rank = stack.rankOf(id);
    const hidden = !stack.open && rank >= MAX_VISIBLE_LAYERS;
    const behind = !stack.open && rank > 0;
    const inert = behind ? { inert: '' } : {};
    return createPortal(
        <div
            className={`wc-slot${behind ? ` b${Math.min(rank, MAX_VISIBLE_LAYERS)}` : ''}${hidden ? ' gone' : ''}`}
            style={{ order: rank }}
            aria-hidden={behind || undefined}
            {...inert}
        >
            {folded ? (
                <button type="button" className="wpill" onClick={() => stack.toggleFold(id)} aria-label={`${title}${percent === null ? '' : `, ${percent}%`}. Show`} style={{ position: 'relative' }}>
                    <span className="ui">{finished ? <CheckGlyph className="i" aria-hidden="true" /> : <span className="pd-spin" aria-hidden="true" />}</span>
                    <b>{title}</b>
                    {percent === null ? null : <em>{percent}%</em>}
                    <span className="wf"><ChevGlyph className="i" style={{ transform: 'rotate(-90deg)' }} aria-hidden="true" /></span>
                    {percent === null ? null : <span className="pbar2"><i style={{ width: `${percent}%` }} /></span>}
                </button>
            ) : (
                typeof children === 'function' ? (
                    <div className="wc-fw own">{children(() => stack.toggleFold(id))}</div>
                ) : (
                    <div className="wc-fw">
                        {children}
                        <button type="button" className="wfold" onClick={() => stack.toggleFold(id)} aria-label={`Fold ${title}`}>
                            <ChevGlyph className="i" style={{ transform: 'rotate(90deg)' }} aria-hidden="true" />
                        </button>
                    </div>
                )
            )}
        </div>,
        stack.host,
    );
};
