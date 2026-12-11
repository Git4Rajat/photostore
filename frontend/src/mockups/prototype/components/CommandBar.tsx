import React, { useEffect, useState } from 'react';
import { Wrench as WrenchScrewdriverIcon } from 'lucide-react';
import {
    AddToAlbumGlyph as AddToAlbumIcon,
    DownloadGlyph as DownloadIcon,
    CalendarGlyph as CalendarIcon,
    HeartGlyph as HeartIcon,
    MoreGlyph as MoreIcon,
    RemoveFromAlbumGlyph as MinusCircleIcon,
    StarGlyph as StarIcon,
    TrashGlyph as TrashIcon, CloseGlyph as XMarkIcon } from './RedesignIcons';
import { Menu, Stars } from './bits';
import { AddToAlbumSheet } from './AddToAlbumMenu';
import { DateForm } from './SetDateMenu';
import BottomSheet from './BottomSheet';
import { confirmDeleteItems } from './confirmDelete';
import { shownAlbum, useStore } from '../store';
import { downloadPhoto } from '../media';

/**
 * The selection's action bar. On a phone it takes the tab bar's place (the tab
 * bar hides while selecting) instead of floating over it; on a desktop it sits
 * at the bottom of the window. Labelled actions, Delete last and in red.
 * Sharing is album-only, so there is no per-photo Share here.
 * The Gallery shows Cancel and the count in its own header; every other page
 * gets them here, the one always-reachable way out once scrolled away.
 */
const CommandBar: React.FC = () => {
    const { selection, selectMode, ratePhotos, toggleLike, photoById, deletePhotos, removePhotosFromAlbum, route, albums, navigate, toast, clearSelection, setSelectMode } = useStore();
    // The album on screen, not just ?albumId: the bare Albums tab shows the
    // first album without putting its id in the URL.
    const openAlbumId = shownAlbum(route, albums)?.id;
    const [albumOpen, setAlbumOpen] = useState(false);
    const [moreOpen, setMoreOpen] = useState(false);
    const [moreMode, setMoreMode] = useState<'list' | 'date'>('list');
    const [bar, setBar] = useState<HTMLDivElement | null>(null);
    const showing = selection.length > 0 || (selectMode && (route.page === 'gallery' || route.page === 'albums'));
    // Running widgets sit above this bar, so they read its height from the page.
    useEffect(() => {
        const root = document.documentElement;
        if (!bar) return undefined;
        const publish = () => root.style.setProperty('--pt-selbar-h', `${Math.round(bar.getBoundingClientRect().height)}px`);
        publish();
        const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(publish);
        observer?.observe(bar);
        return () => { observer?.disconnect(); root.style.removeProperty('--pt-selbar-h'); };
    }, [bar, showing]);
    // Photos and an open album show Cancel and the count in their own header.
    const inGallerySelect = selectMode && (route.page === 'gallery' || (route.page === 'albums' && Boolean(openAlbumId)));
    if (!selection.length && !inGallerySelect) return null;
    const none = selection.length === 0;

    const confirmDelete = async () => {
        const ids = selection;
        if (await confirmDeleteItems(ids.length)) deletePhotos(ids);
    };
    // Like everything selected; if it is all liked already, unlike it all.
    const allLiked = !none && selection.every((id) => photoById(id)?.liked);
    const likeSelection = () => {
        selection.filter((id) => Boolean(photoById(id)?.liked) === allLiked).forEach((id) => toggleLike(id));
        toast(allLiked ? `Removed ${selection.length} from Likes` : `Liked ${selection.length}`);
    };

    // One file after another: browsers only allow a burst of downloads if they follow a tap, and a
    // short gap keeps each from being dropped.
    const downloadSelection = async () => {
        const photos = selection.map((id) => photoById(id)).filter((p): p is NonNullable<typeof p> => Boolean(p));
        toast(photos.length === 1 ? 'Download started' : `Downloading ${photos.length} items…`);
        let failed = 0;
        for (const photo of photos) {
            try { await downloadPhoto(photo); } catch { failed += 1; }
            await new Promise((resolve) => setTimeout(resolve, 400));
        }
        if (failed) toast(`${failed} of ${photos.length} couldn’t be downloaded`, undefined, undefined, 'error');
    };

    return (
        <div className="pt-action-bar" ref={setBar} role="toolbar" aria-label="Selection actions">
            {!inGallerySelect && (
                <button type="button" className="pt-ab-btn pt-ab-count" onClick={() => { clearSelection(); setSelectMode(false); }} aria-label="Clear selection">
                    <XMarkIcon /> <span>{selection.length} selected</span>
                </button>
            )}
            {/* Inside an album the first action takes photos out of it and
                nothing more; they stay in the library. */}
            {openAlbumId && (
                <button type="button" className="pt-ab-btn accent" disabled={none} onClick={() => removePhotosFromAlbum(openAlbumId, selection)}>
                    <MinusCircleIcon /> <span>Remove</span>
                </button>
            )}
            <button type="button" className={`pt-ab-btn${allLiked ? ' on' : ''}`} disabled={none} aria-pressed={allLiked} onClick={likeSelection}>
                <HeartIcon fill={allLiked ? 'currentColor' : 'none'} /> <span>Like</span>
            </button>
            <Menu
                align="right"
                renderTrigger={(toggle) => (
                    <button type="button" className="pt-ab-btn" disabled={none} onClick={toggle}>
                        <StarIcon /> <span>Rate</span>
                    </button>
                )}
            >
                {(close) => (
                    <div className="pt-fm-menu">
                        <div className="pt-fm-rate">
                            <span><StarIcon /> Rate {selection.length > 1 ? `${selection.length} items` : 'item'}</span>
                            <Stars value={0} onRate={(n) => { ratePhotos(selection, n); toast(`Rated ${selection.length} · ${n}★`); close(); clearSelection(); }} size={22} />
                        </div>
                    </div>
                )}
            </Menu>
            <button type="button" className="pt-ab-btn" disabled={none} onClick={() => navigate('tools', { filenames: selection.slice(0, 50).join(',') })}>
                <WrenchScrewdriverIcon /> <span>Workbench</span>
            </button>
            <button type="button" className="pt-ab-btn" disabled={none} aria-haspopup="dialog" onClick={() => { setMoreMode('list'); setMoreOpen(true); }}>
                <MoreIcon /> <span>More</span>
            </button>
            <button type="button" className="pt-ab-btn danger" disabled={none} onClick={() => void confirmDelete()}>
                <TrashIcon /> <span>Delete</span>
            </button>

            {/* Rendered outside the More menu so the sheet survives that menu
                closing (it's portalled to <body>; a click inside it reads as an
                outside-click to the popover). */}
            <BottomSheet open={moreOpen} onClose={() => setMoreOpen(false)} title={`${selection.length} selected`}>
                {moreMode === 'date' ? (
                    <DateForm ids={selection} close={() => setMoreOpen(false)} onSaved={clearSelection} />
                ) : (
                    <div className="pt-fm-menu pt-more-sheet">
                        <button type="button" className="pt-fm-item" onClick={() => { setMoreOpen(false); setAlbumOpen(true); }}>
                            <AddToAlbumIcon /> Add to album
                        </button>
                        <button type="button" className="pt-fm-item" onClick={() => setMoreMode('date')}>
                            <CalendarIcon /> Set date
                        </button>
                        <button type="button" className="pt-fm-item" onClick={() => { setMoreOpen(false); void downloadSelection(); }}>
                            <DownloadIcon /> Download originals
                        </button>
                    </div>
                )}
            </BottomSheet>
            <AddToAlbumSheet open={albumOpen} onClose={() => setAlbumOpen(false)} photoIds={selection} onAdded={clearSelection} />
        </div>
    );
};

export default CommandBar;
