import { schedulePendingEditsReconciliation, subscribeSourceEdits } from '../../services/reconcilePendingEdits';
import { publishNotification } from '../../services/notificationSink';
import { applyPendingEdits, beginPendingEdit, confirmPendingEdit, rollbackPendingEdit, pendingEditScope, pendingEditReadTokens, pendingPeopleEnrichmentIds, hasSourceConfirmation, savePendingEdits, applyPendingPhotoCollection } from '../../services/pendingEdits';
import { onIndexReady, reportIndexBuilding } from '../../services/indexBuilding';
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { SUGGESTIONS } from './data';
import { get, post } from '../../services/apiClient';
import { setPhotoRotation } from './media';
import { isReadOnly, READ_ONLY_MESSAGE } from './readOnlyState';
import { failedDeleteIds } from '../../services/photoDeleteResult';
import { clearLocalSortIndexRemovals, getCachedSortPreview, getLocalSortIndex, invalidateLocalSortIndex, isServerPagedLibrary, removeLocalSortIndexRows, type SortIndexRow } from '../../services/localSortIndex';
import { getCachedMediaToken, getMediaToken, previewUrlForBlob, thumbnailUrlForBlob, type MediaToken } from '../../services/mediaToken';
import { getLocalAlbumsIndex, invalidateLocalAlbumsIndex } from '../../services/localAlbumsIndex';
import {
    beginAlbumCreate, beginAlbumDelete, rollbackAlbumDelete, previousAlbumDeleteAttempt, clearAlbumDeleteTombstone, hasAlbumDeleteTombstone,
    applyAlbumOperationOverlay, updateAlbumCreateReceipt, albumCreateReadTokens, observeAlbumSourceRows,
    type AlbumCreateReceipt, type AlbumDeleteTombstone,
} from '../../services/albumOperations';
import { invalidateLocalPeopleIndex } from '../../services/localPeopleIndex';
import { resolveThumbnailAccessUrls } from '../../services/thumbnailAccessCache';
import { enqueueBackgroundRequest } from '../../services/backgroundRequestQueue';
import { requestJobPoll } from '../../services/jobNotifications';
import { fetchFailedItems, trackJob } from '../../services/jobTracker';
import { publishLibraryChange } from '../../services/libraryChanges';
import { chunk, measureGridCapacity, pageSizeForCapacity, runWithLimit } from '../../services/gridCapacity';
import faceService from '../../services/faceService';
import * as library from '../../services/libraryClient';
import type { LibraryMember, PendingInvite, ReceivedInvite } from '../../services/libraryClient';
import type { PersonFace } from '../../types/people';
import { isNamedLabel } from '../../utils/people';
import { plural } from '../../utils/format';
import { failureReason } from './toolsActions';
import { albumDisplayName } from '../../utils/albumName';
import { captureWallClock } from '../../utils/captureDate';
import { isLiveClipName, isLiveStillName, liveBaseStem, listJustUploaded, removeJustUploaded, settleJustUploaded, subscribeJustUploaded, type JustUploadedEntry } from '../../services/justUploaded';
import type { Photo as BackendPhoto } from '../../types/uiTypes';
import type {
    Album,
    PageId,
    Person,
    Photo,
    Place,
    Route,
    RouteParams,
    SwatchKey,
    Suggestion,
    ThingTag,
    Toast,
    TrashItem,
    AlbumTrashItem,
} from './types';
import { routeToSearch, searchToRoute } from './routeUrl';

/** The album open on the Albums page: the one ?albumId names. The bare Albums
 *  tab shows album cards, not an album. Undefined off the Albums page and
 *  while an explicit albumId hasn't loaded yet. */
export const shownAlbum = (route: Route, albums: Album[]): Album | undefined => {
    if (route.page !== 'albums') return undefined;
    const id = route.params.albumId;
    return id ? albums.find((a) => a.id === id) : undefined;
};

// ---- backend <-> prototype photo mapping -------------------------------------

/** Quoted album name for failure messages; falls back when the name is unknown. */
const albumTitle = (name?: string | null): string => { const shown = albumDisplayName(name); return shown ? `“${shown}”` : 'the album'; };
/** Names the person a merge folds into, so a failure says which one. */
const mergeTargetLabel = (target?: { name?: string | null }): string => (target?.name ? `“${target.name}”` : 'an unnamed person');

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const PAGE_SIZE = 100; // legacy /photos fallback page size
const LEGACY_MAX_LIMIT = 1000; // the most /photos returns in one request
const KEEP_MAX = 5000; // the most tiles a refresh re-reads to hold the reader's place
// lookup-batch accepts <=200 filenames; enrich in parallel chunks of this size.
const ENRICH_CHUNK = 100;
// How many enrichment chunks run concurrently -- see runWithLimit's doc comment.
const ENRICH_CONCURRENCY = 2;

// The sort/albums/people local indexes all report "unavailable" immediately
// on a cold account instead of blocking (their backend routes kick a
// background rebuild and return right away) -- see the 2026-09-29 forenkla-qa
// HAR investigation. Each caller below used to treat that first null as
// final and fall straight through to its O(library size) legacy endpoint,
// which is exactly the multi-second-to-minutes cost the index exists to
// avoid. A short bounded retry gives the just-kicked-off rebuild a chance to
// land before paying that cost -- and still falls back for a genuinely
// unavailable index (network error, feature not supported) after 3 tries.
const withIndexRetry = async <T,>(fetchIndex: () => Promise<T | null>): Promise<T | null> => {
    for (let attempt = 0; attempt < 3; attempt += 1) {
        const result = await fetchIndex();
        if (result) return result;
        if (isServerPagedLibrary()) return null;   // too big for a client index: retrying cannot help
        if (attempt < 2) await new Promise((resolve) => setTimeout(resolve, 3000));
    }
    return null;
};

const VIEWER_HISTORY_KEY = 'keepsakeViewer';
const isViewerHistoryEntry = (): boolean => Boolean((window.history.state as Record<string, unknown> | null)?.[VIEWER_HISTORY_KEY]);

// Puts `photos` back at the front of `list`, skipping any already there: a
// restore racing a failed delete's rollback must not list a photo twice.
const prependMissing = (photos: Photo[], list: Photo[]): Photo[] => {
    const present = new Set(list.map((p) => p.id));
    const missing = photos.filter((p) => !present.has(p.id));
    return missing.length ? [...missing, ...list] : list;
};

// A photo this browser just uploaded that the indexes do not cover yet. It carries
// only what the browser knows; the real row replaces it once the index has the file.
const justUploadedPhoto = (e: JustUploadedEntry): Photo => {
    const valid = captureWallClock(e.captureDate);
    return {
        id: e.filename,
        filename: e.filename,
        swatch: swatchFor(e.filename),
        dateLabel: valid ? `${MONTHS[valid.getMonth()]} ${valid.getDate()}, ${valid.getFullYear()}` : 'Undated',
        year: valid ? valid.getFullYear() : 0,
        rating: 0,
        liked: false,
        placeId: null,
        personIds: [],
        tags: [],
        thumbnailUrl: e.thumbnailUrl ?? '',
        captureDate: e.captureDate,
        processing: { thumbnail: 'pending' },
        pendingIndex: true,
    };
};

// Stable placeholder swatch derived from the filename, so a photo shows the same
// tint every render while its real thumbnail loads.
export const swatchFor = (filename: string): SwatchKey => {
    let hash = 0;
    for (let i = 0; i < filename.length; i += 1) {
        hash = (hash * 31 + filename.charCodeAt(i)) | 0;
    }
    const n = (Math.abs(hash) % 8) + 1;
    return `s${n}` as SwatchKey;
};

export const mapPhoto = (b: BackendPhoto, token: MediaToken | null = getCachedMediaToken()): Photo => {
    b = applyPendingEdits('photo', b.filename, b);
    // No capture date means undated, not "uploaded on": the grid lists those last, flagged.
    const iso = b.captureDate || null;
    const valid = captureWallClock(iso);
    return {
        id: b.filename,
        filename: b.filename,
        swatch: swatchFor(b.filename),
        dateLabel: valid ? `${MONTHS[valid.getMonth()]} ${valid.getDate()}, ${valid.getFullYear()}` : 'Undated',
        year: valid ? valid.getFullYear() : 0,
        rating: b.rating ?? 0,
        liked: Boolean(b.liked),
        likes: b.likes,
        placeId: null,
        personIds: (b.people ?? []).map((p) => p.personId),
        tags: b.tags ?? [],
        // Token mode: the backend sends a blob name and the browser builds the
        // direct URL; otherwise (or for proxy fallbacks) the backend's URL.
        thumbnailUrl: (b.thumbnailBlob && token ? thumbnailUrlForBlob(b.thumbnailBlob, token) : '') || b.thumbnailUrl,
        rotation: b.rotation,
        thumbnailRotation: b.thumbnailRotation,
        captureDate: iso,
        ...(b.dateSource ? { dateSource: b.dateSource } : {}),
        processing: b.processing,
        ...(b.liveClip ? { liveClip: b.liveClip } : {}),
    };
};

// v4 snapshots carry the complete tile; older snapshots use enrichment only
// while the indexer upgrades them in the background.
export const galleryIndexPhoto = (row: SortIndexRow, token: MediaToken | null): Photo => {
    const edit = applyPendingEdits('photo', row.filename, { rating: row.rating, likes: row.likes, captureDate: row.captureDate, dateSource: row.dateSource, ...row.gallery });
    row = { ...row, rating: edit.rating, likes: edit.likes, captureDate: edit.captureDate ?? null,
        ...(edit.dateSource ? { dateSource: edit.dateSource } : {}),
        ...(row.gallery ? { gallery: { ...row.gallery, ...edit } } : {}) };
    const iso = row.captureDate || null;
    const valid = captureWallClock(iso);
    return {
        id: row.filename,
        filename: row.filename,
        swatch: swatchFor(row.filename),
        dateLabel: valid ? `${MONTHS[valid.getMonth()]} ${valid.getDate()}, ${valid.getFullYear()}` : 'Undated',
        year: valid ? valid.getFullYear() : 0,
        rating: row.rating,
        liked: row.gallery?.liked ?? false,
        likes: row.likes,
        placeId: null,
        personIds: row.gallery?.personIds ?? [],
        tags: row.gallery?.tags ?? [],
        rotation: row.gallery?.rotation,
        thumbnailRotation: row.gallery?.thumbnailRotation,
        processing: row.gallery?.processing,
        thumbnailUrl: thumbnailUrlForBlob(row.thumb, token) || `/api/photos/thumbnail/${encodeURIComponent(row.filename)}`,
        captureDate: iso,
        ...(row.dateSource ? { dateSource: row.dateSource } : {}),
        ...(row.gallery?.liveClip ? { liveClip: row.gallery.liveClip } : {}),
    };
};

const rowCaptureTime = (row: SortIndexRow): number => {
    const raw = row.captureDate ? new Date(row.captureDate).getTime() : 0;
    return Number.isFinite(raw) ? raw : 0;
};

const filterRowsForGallery = (rows: SortIndexRow[], filters: GalleryFilters): SortIndexRow[] => (
    rows.filter((row) => {
        // The index can lag a like or rating just saved; the edit journal holds what the user did.
        const { rating, likes } = filters.rating > 0 || filters.likedOnly
            ? applyPendingEdits('photo', row.filename, { rating: row.rating, likes: row.likes })
            : row;
        if (filters.rating > 0 && (Number(rating) || 0) < filters.rating) return false;
        if (filters.likedOnly && (Number(likes) || 0) <= 0) return false;
        if (filters.media === 'video' && !isVideoFilename(row.filename)) return false;
        if (filters.media === 'photo' && isVideoFilename(row.filename)) return false;
        if (filters.media === 'live' && !row.gallery?.liveClip) return false;
        return true;
    })
);

const sortRowsForGallery = (rows: SortIndexRow[]): SortIndexRow[] => (
    [...rows].sort((a, b) => {
        const at = rowCaptureTime(a);
        const bt = rowCaptureTime(b);
        if (at !== bt) return bt - at;
        return a.filename < b.filename ? -1 : a.filename > b.filename ? 1 : 0;
    })
);

interface PeoplePageRow { personId: string; name: string; isNamed: boolean; faceCount: number; coverFaceId?: string }
interface PeoplePageResponse {
    available?: boolean; rows?: PeoplePageRow[]; total?: number; hasMore?: boolean; sourceVersion?: string; consumedRows?: number;
    namedCount?: number; unnamedCount?: number;
}
const readPeoplePage = async (url: string): Promise<PeoplePageResponse> => {
    const scope = pendingEditScope();
    const tokens = pendingEditReadTokens(scope);
    const response = await get<PeoplePageResponse>(url);
    const consumedRows = response.rows?.length ?? 0;
    const rows = response.rows?.map(row => applyPendingEdits('person', row.personId, row, response.sourceVersion, scope, tokens));
    const params = new URL(url, 'https://local.invalid').searchParams;
    const needle = params.get('q')?.trim().toLowerCase() || '';
    if (!params.has('ids') && Number(params.get('offset') || 0) === 0 && response.available && rows) {
        const present = new Set(rows.map(row => row.personId));
        const missing = pendingPeopleEnrichmentIds(present, needle, scope);
        for (let start = 0; start < missing.length; start += 50) {
            const extra = await get<PeoplePageResponse>(`/api/persons/page?ids=${encodeURIComponent(missing.slice(start,start+50).join(','))}&limit=50`);
            for (const row of extra.rows || []) {
                const patched = applyPendingEdits('person', row.personId, row, extra.sourceVersion, scope, tokens);
                if (!present.has(row.personId) && (!needle || patched.name?.toLowerCase().includes(needle))) {
                    rows.push(patched); present.add(row.personId);
                }
            }
        }
    }
    const matching = needle ? rows?.filter(row => row.name?.toLowerCase().includes(needle)) : rows;
    schedulePendingEditsReconciliation();
    return { ...response, consumedRows, rows: matching };
};
const PEOPLE_PAGE = 120;
const mapPersonRow = (r: PeoplePageRow): Person => {
    r = applyPendingEdits('person', r.personId, r);
    const named = isNamedLabel(r.name);
    return {
        id: r.personId,
        name: named ? r.name : null,
        swatch: swatchFor(r.personId),
        photoIds: [],
        // The avatar loader turns this into a direct storage URL (face-crop token); the path is only the
        // fallback that generates a crop that doesn't exist yet.
        coverThumbnailUrl: r.coverFaceId ? `/api/faces/crop/${encodeURIComponent(r.coverFaceId)}` : undefined,
        faceCount: r.faceCount,
    };
};

const facesToPhotos = (faces: PersonFace[]): Photo[] => {
    const seen = new Set<string>();
    const out: Photo[] = [];
    for (const face of faces) {
        const filename = face.filename;
        if (!filename || seen.has(filename)) continue;
        seen.add(filename);
        out.push({
            id: filename,
            filename,
            swatch: swatchFor(filename),
            dateLabel: '',
            year: 0,
            rating: 0,
            liked: false,
            placeId: null,
            personIds: [],
            tags: [],
            thumbnailUrl: face.thumbnailUrl,
        });
    }
    return out;
};

interface ExploreGroup {
    label: string;
    count: number;
    photo?: BackendPhoto;
    latitude?: string;
    longitude?: string;
}

// A cover is shown large, so it uses the photo's preview rather than its 120 px thumbnail; the
// thumbnail stays as the fallback until the preview's name is known.
const previewCover = (photo?: BackendPhoto): string | undefined => {
    if (!photo) return undefined;
    const preview = previewUrlForBlob(getCachedSortPreview(photo.filename) || photo.thumbnailBlob);
    return preview || photo.thumbnailUrl;
};

const mapPlace = (g: ExploreGroup): Place => ({
    id: g.label,
    name: g.label,
    swatch: swatchFor(g.label),
    count: g.count,
    coverThumbnailUrl: previewCover(g.photo),
    latitude: g.latitude,
    longitude: g.longitude,
});

const mapThing = (g: ExploreGroup): ThingTag => ({
    id: g.label,
    name: g.label,
    count: g.count,
    swatch: swatchFor(g.label),
    coverThumbnailUrl: previewCover(g.photo),
});

// Whole days left on a share link (0 = no expiry): the fallback a server that
// predates keepExpiry applies. Rounded up and at least 1, so it never shortens
// the link into "expires now" or turns it into "never expires".
const daysLeftOnLink = (expiresAt?: string): number => {
    if (!expiresAt) return 0;
    const ms = Date.parse(expiresAt) - Date.now();
    return Number.isFinite(ms) ? Math.max(1, Math.ceil(ms / 86_400_000)) : 1;
};

// Build the set of distinct photos a person appears in, from their face list.

interface ViewerState {
    ids: string[];
    index: number;
    // When true, the viewer is backed by the gallery's infinite list: its ids
    // grow as more pages load, and nearing the end triggers a fetch. Viewers
    // opened from a fully-loaded set (albums, a person, search) leave this off.
    extendable?: boolean;
}

export type MediaFilter = 'all' | 'photo' | 'video' | 'live';

interface GalleryFilters {
    rating: number;
    likedOnly: boolean;
    /** Photos, videos or Live Photos only -- applied to the index so paging and counts stay right. */
    media: MediaFilter;
}

export interface CaptureRange {
    // Inclusive ISO date bounds (yyyy-mm-dd) passed to /photos as
    // captureStart/captureEnd; either end may be omitted for an open range.
    start?: string;
    end?: string;
    label: string;
}

// Shape of GET /photos/timeline (see backend build_timeline_summary): a nested
// year -> month -> day count tree the gallery's timeline rail is built from.
export interface TimelineSummary {
    years: Record<string, {
        count: number;
        coverFilename?: string;
        coverThumbnailUrl?: string;
        months: Record<string, {
            count: number;
            days: Record<string, number>;
            coverFilename?: string;
            coverThumbnailUrl?: string;
        }>;
    }>;
    firstDate: string | null;
    lastDate: string | null;
    undatedCount: number;
    totalCount: number;
}

const VIDEO_EXT_RE = /\.(mp4|mov|m4v|webm|avi|mkv|3gp|hevc)$/i;
export const isVideoFilename = (filename: string): boolean => VIDEO_EXT_RE.test(filename);

interface Store {
    route: Route;
    photos: Photo[];
    albums: Album[];
    people: Person[];
    members: LibraryMember[];
    pendingInvites: PendingInvite[];
    receivedInvites: ReceivedInvite[];
    libraryName: string;
    isOwner: boolean;
    maxMembers: number;
    membersLoading: boolean;
    places: Place[];
    things: ThingTag[];
    suggestions: Suggestion[];
    trash: TrashItem[];
    trashLoading: boolean;
    albumTrash: AlbumTrashItem[];
    albumTrashLoading: boolean;
    selection: string[];
    viewer: ViewerState | null;
    toasts: Toast[];

    // photo loading (server-paged)
    photosLoading: boolean;
    hasMorePhotos: boolean;
    totalPhotos: number | null;
    loadMorePhotos: () => void;
    reloadPhotos: () => void;
    applyExternalPhotoDeleteCount: (count: number) => void;

    // gallery filters / timeline
    mediaFilter: MediaFilter;
    setMediaFilter: (filter: MediaFilter) => void;
    galleryFilters: GalleryFilters;
    setGalleryRating: (rating: number) => void;
    setGalleryLikedOnly: (likedOnly: boolean) => void;
    jumpToGalleryDate: (date: string, anchorFilename?: string) => Promise<string | null>;
    captureRange: CaptureRange | null;
    setCaptureRange: (range: CaptureRange | null) => void;
    timeline: TimelineSummary | null;

    // explore (places / things from /explore)
    exploreLoading: boolean;
    reloadExplore: () => void;
    // Promise-returning counterpart of reloadExplore, for callers (the
    // Explore tab's own mount effect) that need to queue/await/cancel it
    // instead of firing it unconditionally -- see that page's mount effect.
    fetchExplore: () => Promise<void>;

    // lookups
    photoById: (id: string) => Photo | undefined;
    photosByIds: (ids: string[]) => Photo[];
    albumById: (id: string) => Album | undefined;
    personById: (id: string) => Person | undefined;
    // Merges photos from a source outside the paginated gallery list (e.g.
    // /photos/search results) into the shared lookup so the viewer can find
    // them by id. See photoIndex below.
    registerPhotos: (list: Photo[]) => void;

    // navigation
    navigate: (page: PageId, params?: RouteParams) => void;

    // selection
    toggleSelect: (id: string) => void;
    selectMany: (ids: string[]) => void;
    clearSelection: () => void;
    // iOS-style explicit selection mode: photo grids only show checkboxes and
    // treat a tap as "toggle selection" while this is on, so scrolling can't
    // trigger accidental selections. Reset on navigate / clear.
    selectMode: boolean;
    setSelectMode: (on: boolean) => void;

    // viewer
    openViewer: (ids: string[], index: number, opts?: { extendable?: boolean }) => void;
    closeViewer: () => void;
    viewerStep: (delta: number) => void;
    // Open a single photo in the viewer within the gallery sequence, resolving
    // it by exact filename lookup when it isn't on a loaded gallery page yet.
    focusPhoto: (filename: string) => Promise<void>;

    // photo mutations
    ratePhotos: (ids: string[], rating: number) => void;
    /** Gives photos a capture date ('YYYY-MM-DD'), the fix for scans and downloads that carry none. */
    setPhotoDate: (ids: string[], date: string) => void;
    toggleLike: (id: string) => void;
    applyPhotoRotation: (filename: string, rotation: number) => void;
    savePhotoRotation: (filename: string, rotation: number, previous: number) => void;
    deletePhotos: (ids: string[]) => void;
    /** `photos` are the objects to put back; Undo passes the ones it deleted,
     *  since by then the store may no longer hold them anywhere. */
    restorePhotos: (ids: string[]) => void;
    restoreAllTrash: () => void;
    purgePhoto: (id: string) => void;
    purgeAllTrash: () => void;
    reloadTrash: () => void;
    reloadAlbumTrash: () => void;
    restoreAlbum: (id: string) => void;
    purgeAlbum: (id: string) => void;

    // albums (server-backed)
    albumsLoading: boolean;
    reloadAlbums: () => void;
    // Promise-returning counterpart of reloadAlbums -- see fetchExplore above.
    fetchAlbums: (force?: boolean) => Promise<void>;
    openAlbum: (id: string) => Promise<void>;
    isAlbumMissing: (id: string) => boolean;
    isAlbumOpenFailed: (id: string) => boolean;
    isAlbumOpenTerminal: (id: string) => boolean;
    albumPhotosById: (id: string) => Photo[] | undefined;
    isAlbumPhotosLoading: (id: string) => boolean;
    loadMoreAlbumPhotos: (id: string) => void;
    albumPhotosTotal: (id: string) => number | undefined;
    albumPhotosHasMore: (id: string) => boolean;
    createAlbum: (name?: string) => Promise<string>;
    autoCreateAlbum: (rule: string) => Promise<{ albumId: string; count: number; message?: string }>;
    renameAlbum: (id: string, name: string) => void;
    addPhotosToAlbum: (albumId: string, ids: string[]) => Promise<void>;
    removePhotosFromAlbum: (albumId: string, ids: string[]) => void;
    deleteAlbum: (id: string) => void;
    deleteAlbums: (ids: string[]) => void;
    /**
     * Resolves false when the change didn't land (the error is already toasted).
     * An existing access code is kept unless `accessCode` replaces it or
     * `clearAccessCode` removes it, and leaving out `expiresInDays` keeps the
     * link's current expiry.
     */
    shareAlbum: (id: string, opts: { expiresInDays?: number; accessCode?: string; clearAccessCode?: boolean }) => Promise<boolean>;
    revokeAlbum: (id: string) => Promise<void>;

    // people (server-backed)
    peopleLoading: boolean;
    /** Clusters in the library / how many still need a name (the list below loads a screenful at a time). */
    peopleTotal: number;
    peopleUnnamedTotal: number;
    peopleHasMore: boolean;
    /** The server's paged people list could not be loaded (index still building, or a network error). */
    peopleUnavailable: boolean;
    loadMorePeople: () => void;
    /** Server-side name search (not stored in the list). */
    searchPeople: (query: string, limit?: number) => Promise<Person[]>;
    reloadPeople: () => void;
    // Promise-returning counterpart of reloadPeople -- see fetchExplore above.
    fetchPeople: () => Promise<void>;
    openPerson: (id: string) => void;
    personPhotosById: (id: string) => Photo[] | undefined;
    /** Total photos of the person on the server (the list below fills in a screenful at a time). */
    personPhotosTotal: (id: string) => number | undefined;
    personPhotosHasMore: (id: string) => boolean;
    loadMorePersonPhotos: (id: string) => void;
    personPhotosLoading: boolean;
    renamePerson: (id: string, name: string) => void;
    findMoreFaces: (id: string) => Promise<void>;
    mergePeople: (sourceId: string, targetId: string) => void;
    mergePeopleBatch: (targetId: string, sourceIds: string[]) => void;
    deletePerson: (id: string) => void;
    deletePeopleBatch: (ids: string[]) => void;
    mergeSuggestionsBatch: (pairs: Array<{ targetPersonId: string; mergeIds: string[] }>) => void;
    removeFacesBatch: (faceIds: string[]) => void;
    applyExternalPeopleRemoval: (ids: string[]) => void;

    // members / sharing (server-backed shared libraries)
    reloadMembers: () => void;
    // Promise-returning counterpart of reloadMembers -- see fetchExplore above.
    fetchMembers: () => Promise<void>;
    invite: (email: string, targetType: 'join' | 'fresh') => void;
    revokeInvite: (inviteId: string) => void;
    removeMember: (userId: string) => void;
    renameLibrary: (name: string) => void;

    // toasts
    toast: (message: string, actionLabel?: string, onAction?: () => void, tone?: 'info' | 'error') => void;
    pendingToast: (message: string) => () => void;
    dismissToast: (id: string) => void;
}

const StoreContext = createContext<Store | null>(null);

let idSeq = 1000;
const nextId = () => `x${idSeq++}`;

export const StoreProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
    // Seeded from the current URL (not always 'gallery') so a refresh/shared
    // link restores whatever page the address bar already says -- see
    // routeUrl.ts and navigate() below, which keeps the two in sync going
    // forward.
    const [route, setRoute] = useState<Route>(() => (
        typeof window === 'undefined' ? { page: 'gallery', params: {} } : searchToRoute(window.location.search)
    ));
    // Photos the gallery's own fetches produced. `photos` (below) is this plus the
    // just-uploaded overlay; every setPhotos edit applies to the fetched list only.
    const [indexedPhotos, setPhotos] = useState<Photo[]>([]);
    const [photosLoading, setPhotosLoading] = useState<boolean>(true);
    const [hasMorePhotos, setHasMorePhotos] = useState<boolean>(true);
    const [totalPhotos, setTotalPhotos] = useState<number | null>(null);
    // A delete is authoritative before the derived gallery index catches up.
    // Never let a stale refresh raise the visible count above this ceiling.
    const photoCountCeilingRef = useRef<number | null>(null);
    const [mediaFilter, setMediaFilterState] = useState<MediaFilter>('all');
    const [galleryFilters, setGalleryFiltersState] = useState<GalleryFilters>({ rating: 0, likedOnly: false, media: 'all' });
    const [captureRange, setCaptureRangeState] = useState<CaptureRange | null>(null);
    const [timeline, setTimeline] = useState<TimelineSummary | null>(null);
    const captureRangeRef = useRef<CaptureRange | null>(null);
    const justUploaded = useSyncExternalStore(subscribeJustUploaded, listJustUploaded, listJustUploaded);
    // The overlay is only correct for the unfiltered, undated gallery: a rating/liked
    // filter or date window would show photos that do not match it.
    const overlayApplies = galleryFilters.rating === 0 && !galleryFilters.likedOnly && galleryFilters.media === 'all' && !captureRange;
    const overlayExtra = useMemo<JustUploadedEntry[]>(() => {
        if (!overlayApplies || !justUploaded.length) return [];
        const have = new Set(indexedPhotos.map((p) => p.id));
        // A clip whose still is already in the gallery is that still's Live Photo, not a video.
        const stills = new Set(indexedPhotos.filter((p) => isLiveStillName(p.filename)).map((p) => liveBaseStem(p.filename)));
        return justUploaded.filter((e) => !have.has(e.filename) && !(isLiveClipName(e.filename) && stills.has(liveBaseStem(e.filename))));
    }, [overlayApplies, justUploaded, indexedPhotos]);
    const photos = useMemo<Photo[]>(
        () => (overlayExtra.length ? [...overlayExtra.filter((e) => !e.compact).map(justUploadedPhoto), ...indexedPhotos] : indexedPhotos),
        [overlayExtra, indexedPhotos],
    );
    const galleryFiltersRef = useRef<GalleryFilters>({ rating: 0, likedOnly: false, media: 'all' });
    const photoOffsetRef = useRef(0);
    const photoLoadingRef = useRef(false);
    const photoHasMoreRef = useRef(true);
    // A reset (filters/range changed) that arrives while a fetch is already
    // in flight gets dropped by fetchPhotos' busy guard below -- harmless if
    // the in-flight fetch hasn't read galleryFiltersRef/captureRangeRef yet
    // (it'll pick up the new values itself), but a second filter change often
    // lands *after* that read (the enrichment chunk loop that follows it is
    // the slow part), in which case the dropped reset is never retried and
    // the grid is stuck showing the superseded filter. Flagging it here means
    // fetchPhotos' own `finally` fires one more reset once it's free, so the
    // final fetch always reflects whatever filters/range are current by then.
    const pendingResetRef = useRef(false);
    // Where the loaded tiles start (not 0 after a date jump), and whether the next reset keeps them.
    const windowStartRef = useRef(0);
    const keepWindowRef = useRef(false);
    const [albums, setAlbums] = useState<Album[]>([]);
    // The latest albums for callbacks that must not re-create on every list change.
    const albumsRef = useRef<Album[]>(albums);
    albumsRef.current = albums;
    const [albumsLoading, setAlbumsLoading] = useState<boolean>(true);
    const albumsLoadedAtRef = useRef<number | null>(null);
    const albumsFetchRef = useRef<Promise<void> | null>(null);
    const albumsRefreshPendingRef = useRef(false);
    // Album pages live in the session store, so navigation preserves them.
    const [albumPhotos, setAlbumPhotos] = useState<Record<string, Photo[]>>({});
    const albumPhotosRef = useRef(albumPhotos);
    albumPhotosRef.current = albumPhotos;
    // Keyed per album id -- a single shared flag raced when switching albums
    // quickly: a fast fetch for album B finishing after a slow fetch for album
    // A was still in flight cleared the flag for both, so A's still-loading,
    // still-undefined photo list briefly read as "no photos in this album".
    const [albumPhotosLoadingIds, setAlbumPhotosLoadingIds] = useState<Record<string, boolean>>({});
    // Distinguishes "still resolving" from "the backend confirmed this id
    // doesn't exist" so AlbumsPage can show an explicit not-found state
    // instead of silently substituting an unrelated album (see item 7,
    // docs/audits/red-dress-album-incident-2026-10-22.md).
    const [albumNotFoundIds, setAlbumNotFoundIds] = useState<Record<string, boolean>>({});
    // A transient failure (network/5xx) is not "not found" -- it must stay
    // retryable rather than silently leaving the page spinning forever (see
    // docs/audits/album-persistence-2026-10-22.md finding #6).
    const [albumOpenTerminalIds, setAlbumOpenTerminalIds] = useState<Record<string, boolean>>({});
    const [albumOpenFailedIds, setAlbumOpenFailedIds] = useState<Record<string, boolean>>({});
    const [placesState, setPlacesState] = useState<Place[]>([]);
    const [thingsState, setThingsState] = useState<ThingTag[]>([]);
    const [exploreLoading, setExploreLoading] = useState<boolean>(true);
    const [people, setPeople] = useState<Person[]>([]);
    const [peopleLoading, setPeopleLoading] = useState<boolean>(true);
    const [peopleTotal, setPeopleTotal] = useState(0);
    const [peopleUnnamedTotal, setPeopleUnnamedTotal] = useState(0);
    const [peopleHasMore, setPeopleHasMore] = useState(false);
    const [peopleUnavailable, setPeopleUnavailable] = useState(false);
    const [extraPeople, setExtraPeople] = useState<Record<string, Person>>({});
    const peopleOffsetRef = useRef(0);
    const peopleLoadingMoreRef = useRef(false);
    // `previous` chains to the edit this one superseded, so a failed rename
    // can walk back past other failed predecessors to the nearest edit that
    // actually saved (or off the end of the chain) instead of reinstalling a
    // predecessor that never saved either -- see renamePerson's catch.
    // `serverName` carries the baseline from *before the whole chain started*
    // forward through every edit in it: once the first edit's optimistic
    // setPeople/setExtraPeople call runs, re-reading `people`/`extraPeople`
    // from a later edit in the same chain would only observe that still-
    // unsaved optimistic name, not the true last-confirmed one.
    type PersonNameEdit = { name: string | null; saved: boolean; failed?: boolean; observedRead?: number; scope: string; previous?: PersonNameEdit; serverName: string | null };
    const personNameEditsRef = useRef(new Map<string, PersonNameEdit>());
    const peopleReadSequenceRef = useRef(0);
    const peopleFetchSequenceRef = useRef(0);
    const reconcilePersonName = useCallback((person: Person, read: number): Person => {
        const edit = personNameEditsRef.current.get(person.id);
        if (!edit) return person;
        if (edit.scope !== pendingEditScope() || (edit.saved && hasSourceConfirmation('person', person.id, 'name'))) {
            personNameEditsRef.current.delete(person.id);
            return person;
        }
        if (edit.observedRead !== undefined && read > edit.observedRead && person.name !== edit.name) {
            // A later read may contain a subsequent edit from another client.
            personNameEditsRef.current.delete(person.id);
            return person;
        }
        if (edit.saved && person.name === edit.name) edit.observedRead = Math.max(edit.observedRead ?? 0, read);
        return { ...person, name: edit.name };
    }, []);
    // Photo deletion updates loaded person counts immediately. Keep the
    // resulting upper bound until the People index publishes a count at or
    // below it, so an older snapshot cannot put the deleted face back.
    const peopleFaceCountCeilingsRef = useRef<Map<string, number>>(new Map());
    const peopleFaceCountsRef = useRef<Map<string, number>>(new Map());
    // Successful person deletes are immediately authoritative in the person
    // table, but the paged People index can remain stale while its replacement
    // is being published. Keep those ids hidden so a refresh cannot resurrect
    // a tile whose next delete would correctly return 404.
    const deletedPeopleRef = useRef<Set<string>>(new Set());
    const [personPhotos, setPersonPhotos] = useState<Record<string, Photo[]>>({});
    const [personPhotosLoading, setPersonPhotosLoading] = useState<boolean>(false);
    const [members, setMembers] = useState<LibraryMember[]>([]);
    const [pendingInvites, setPendingInvites] = useState<PendingInvite[]>([]);
    const [receivedInvites, setReceivedInvites] = useState<ReceivedInvite[]>([]);
    const [libraryName, setLibraryName] = useState<string>('');
    const [isOwner, setIsOwner] = useState<boolean>(false);
    const [maxMembers, setMaxMembers] = useState<number>(15);
    const [membersLoading, setMembersLoading] = useState<boolean>(true);
    const [trash, setTrash] = useState<TrashItem[]>([]);
    const trashRef = useRef(trash);
    trashRef.current = trash;
    const [trashLoading, setTrashLoading] = useState<boolean>(false);
    const [albumTrash, setAlbumTrash] = useState<AlbumTrashItem[]>([]);
    const [albumTrashLoading, setAlbumTrashLoading] = useState<boolean>(false);
    const [selection, setSelection] = useState<string[]>([]);
    const [selectMode, setSelectModeState] = useState<boolean>(false);
    const [viewer, setViewer] = useState<ViewerState | null>(null);
    // Whether the viewer's history entry is live (see openViewer), and whether
    // the next popstate is our own history.back() from closeViewer.
    const viewerOpenRef = useRef(false);
    const closingViewerRef = useRef(false);
    const [toasts, setToasts] = useState<Toast[]>([]);
    const toastTimers = useRef<Record<string, number>>({});

    // Photos fetched outside the paginated gallery list (currently: Ask's
    // /photos/search results) -- merged into photoIndex below so the viewer
    // can resolve them by id. Without this, opening a search result whose
    // photo isn't among the ~100 most-recent gallery photos found nothing,
    // and the viewer's resync effect immediately closed itself.
    const [extraPhotos, setExtraPhotos] = useState<Record<string, Photo>>({});
    const registerPhotos = useCallback((list: Photo[]) => {
        if (!list.length) return;
        setExtraPhotos((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const p of list) {
                if (next[p.id] !== p) {
                    next[p.id] = p;
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
    }, []);

    useEffect(() => subscribeSourceEdits((scope) => {
        if (scope !== pendingEditScope()) return;
        const patchPhoto = (photo: Photo) => applyPendingEdits('photo', photo.id, photo, undefined, scope);
        const patchPerson = (person: Person): Person => {
            const updated = applyPendingEdits('person', person.id, person, undefined, scope);
            return { ...updated, name: isNamedLabel(updated.name ?? '') ? updated.name : null };
        };
        setPhotos(prev => prev.map(patchPhoto));
        setExtraPhotos(prev => Object.fromEntries(Object.entries(prev).map(([id, photo]) => [id, patchPhoto(photo)])));
        setAlbumPhotos(prev => Object.fromEntries(Object.entries(prev).map(([id, list]) => [id, list.map(patchPhoto)])));
        setPersonPhotos(prev => Object.fromEntries(Object.entries(prev).map(([id, list]) => [id, list.map(patchPhoto)])));
        setAlbums(prev => prev.map(album => applyPendingEdits('album', album.id, album, undefined, scope)));
        setPeople(prev => prev.map(patchPerson));
        setExtraPeople(prev => Object.fromEntries(Object.entries(prev).map(([id, person]) => [id, patchPerson(person)])));
    }), []);

    const photoIndex = useMemo(() => {
        const m = new Map<string, Photo>();
        for (const p of Object.values(extraPhotos)) m.set(p.id, p);
        for (const list of Object.values(albumPhotos)) for (const p of list) m.set(p.id, p);
        for (const list of Object.values(personPhotos)) for (const p of list) m.set(p.id, p);
        // The paginated gallery list is the freshest/most authoritative source
        // (rating/like edits land here first), so it's merged last and wins.
        for (const p of photos) m.set(p.id, p);
        return m;
    }, [photos, albumPhotos, personPhotos, extraPhotos]);

    const photoById = useCallback((id: string) => {
        const photo = photoIndex.get(id);
        return photo ? applyPendingEdits('photo', id, photo) : undefined;
    }, [photoIndex]);
    const photosByIds = useCallback(
        (ids: string[]) => ids.map((id) => photoById(id)).filter((p): p is Photo => Boolean(p)),
        [photoById],
    );
    const albumById = useCallback((id: string) => {
        const album = albums.find((a) => a.id === id);
        return album ? applyPendingEdits('album', id, album) : undefined;
    }, [albums]);
    const personById = useCallback((id: string) => (
        deletedPeopleRef.current.has(id) ? undefined : people.find((p) => p.id === id) ?? extraPeople[id]
    ), [people, extraPeople]);

    useEffect(() => {
        const counts = new Map<string, number>();
        for (const person of people) counts.set(person.id, Math.max(0, person.faceCount ?? 0));
        for (const person of Object.values(extraPeople)) counts.set(person.id, Math.max(0, person.faceCount ?? 0));
        peopleFaceCountsRef.current = counts;
    }, [people, extraPeople]);

    const applyPhotoDeleteCount = useCallback((count: number) => {
        const amount = Math.max(0, Math.floor(Number(count) || 0));
        if (!amount) return;
        setTotalPhotos((current) => {
            if (current === null) return current;
            const next = Math.max(0, current - amount);
            photoCountCeilingRef.current = photoCountCeilingRef.current === null
                ? next
                : Math.min(photoCountCeilingRef.current, next);
            return next;
        });
    }, []);

    const applyPhotoRestoreCount = useCallback((count: number) => {
        const amount = Math.max(0, Math.floor(Number(count) || 0));
        if (!amount) return;
        setTotalPhotos((current) => {
            if (current === null) return current;
            const next = current + amount;
            if (photoCountCeilingRef.current !== null) photoCountCeilingRef.current += amount;
            return next;
        });
    }, []);

    const applyServerPhotoTotal = useCallback((serverTotal: number) => {
        const total = Math.max(0, Math.floor(Number(serverTotal) || 0));
        const ceiling = photoCountCeilingRef.current;
        if (ceiling !== null && total > ceiling) {
            setTotalPhotos(ceiling);
            return;
        }
        photoCountCeilingRef.current = null;
        setTotalPhotos(total);
    }, []);

    // Server-paged fetch: the gallery's path for libraries too large for a client-side sort index
    // (see isServerPagedLibrary) and its fallback whenever the index is unavailable. The backend
    // answers from the library database with one indexed SQL page plus a few batched row reads, so
    // a page costs the same at 10k or 10M photos. With the media token, thumbnails are built
    // client-side from the returned blob names (directMedia), and a page is sized to the screen.
    const fetchPhotosViaLegacyEndpoint = useCallback(async (offset: number, reset: boolean, atLeast = 0): Promise<void> => {
        const scope = pendingEditScope();
        const tokens = pendingEditReadTokens(scope);
        const range = captureRangeRef.current;
        const rangeQuery = `${range?.start ? `&captureStart=${encodeURIComponent(range.start)}` : ''}${range?.end ? `&captureEnd=${encodeURIComponent(range.end)}` : ''}`;
        const filters = galleryFiltersRef.current;
        const filterQuery = `${filters.rating > 0 ? `&minRating=${filters.rating}` : ''}${filters.likedOnly ? '&minLikes=1' : ''}${filters.media !== 'all' ? `&media=${filters.media}` : ''}`;
        const token = getCachedMediaToken();
        const want = Math.max(token ? pageSizeForCapacity(measureGridCapacity()) : PAGE_SIZE, atLeast);
        const rows: BackendPhoto[] = [];
        let res: { photos?: BackendPhoto[]; total?: number; indexBuilding?: boolean; indexPartial?: boolean };
        let full: boolean;
        do {
            const limit = Math.min(LEGACY_MAX_LIMIT, want - rows.length);
            res = await get<typeof res>(
                `/photos?sort=capture&offset=${offset + rows.length}&limit=${limit}${rangeQuery}${filterQuery}${token ? '&directMedia=1' : ''}`,
            );
            res.photos?.forEach(photo => applyPendingEdits('photo', photo.filename, photo, undefined, scope, tokens));
            const page = Array.isArray(res?.photos) ? res.photos : [];
            rows.push(...page);
            full = page.length === limit;
        } while (full && rows.length < want);
        schedulePendingEditsReconciliation();
        reportIndexBuilding('gallery', Boolean(res?.indexBuilding || res?.indexPartial));
        // The tiles that were kept are gone (a large delete): start over from the top.
        if (reset && offset > 0 && !rows.length) return fetchPhotosViaLegacyEndpoint(0, true);
        const list = rows.map((p) => mapPhoto(p));
        if (reset) windowStartRef.current = offset;
        photoOffsetRef.current = offset + list.length;
        photoHasMoreRef.current = full;
        setHasMorePhotos(photoHasMoreRef.current);
        if (typeof res?.total === 'number') applyServerPhotoTotal(res.total);
        setPhotos((prev) => (reset ? list : [...prev, ...list]));
    }, [applyServerPhotoTotal]);

    // v4 gallery pages are entirely index-backed. Older snapshots keep their
    // enrichment path during migration; unavailable/huge indexes page via the
    // server so cold libraries and non-token deployments remain usable.
    const fetchPhotos = useCallback(async (reset: boolean) => {
        if (photoLoadingRef.current) {
            if (reset) pendingResetRef.current = true;
            return;
        }
        if (!reset && !photoHasMoreRef.current) return;
        // This fetch is about to read the current filters/range itself, so any
        // earlier dropped reset request is moot -- clear it to avoid a
        // redundant extra fetch once this one finishes.
        if (reset) pendingResetRef.current = false;
        photoLoadingRef.current = true;
        setPhotosLoading(true);
        const keep = reset && keepWindowRef.current;
        if (reset) keepWindowRef.current = false;
        const start = keep ? windowStartRef.current : 0;
        const held = keep ? Math.max(0, Math.min(photoOffsetRef.current - start, KEEP_MAX)) : 0;
        const offset = reset ? start : photoOffsetRef.current;
        try {
            // Token and sort index load in parallel (both are normally already warm
            // from the session-start preload).
            const [sortIndex, token] = await Promise.all([
                withIndexRetry(getLocalSortIndex),
                getMediaToken().catch(() => null),
            ]);
            if (!sortIndex) {
                throw new Error('sort index unavailable');
            }
            const range = captureRangeRef.current;
            // Ranges are whole days ("2024-01-01".."2024-01-31"), compared with the day on the
            // capture's own clock as the server's timeline counts them. As instants, the end bound
            // was midnight UTC and dropped most of the month's last day.
            const startDay = range?.start ? range.start.slice(0, 10) : null;
            const endDay = range?.end ? range.end.slice(0, 10) : null;
            const rangeFiltered = (startDay === null && endDay === null)
                ? sortIndex
                : sortIndex.filter((row) => {
                    const captured = captureWallClock(row.captureDate);
                    if (!captured) return false;
                    const day = `${captured.getFullYear()}-${String(captured.getMonth() + 1).padStart(2, '0')}-${String(captured.getDate()).padStart(2, '0')}`;
                    if (startDay !== null && day < startDay) return false;
                    if (endDay !== null && day > endDay) return false;
                    return true;
                });
            const sorted = sortRowsForGallery(filterRowsForGallery(rangeFiltered, galleryFiltersRef.current));
            const total = sorted.length;
            // With the media token, thumbnails cost no backend calls, so load as
            // many tiles as the screen needs (a few viewports' worth) per step.
            const pageSize = Math.max(held, token ? pageSizeForCapacity(measureGridCapacity()) : PAGE_SIZE);
            const from = reset && offset >= total ? 0 : offset;
            const pageRows = sorted.slice(from, from + pageSize);
            const pageFilenames = pageRows.map((row) => row.filename);
            if (reset) windowStartRef.current = from;
            photoOffsetRef.current = from + pageFilenames.length;
            photoHasMoreRef.current = from + pageFilenames.length < total;
            setHasMorePhotos(photoHasMoreRef.current);
            applyServerPhotoTotal(total);
            if (pageRows.every((row) => row.gallery)) {
                const list = pageRows.map((row) => galleryIndexPhoto(row, token));
                setPhotos((prev) => (reset ? list : [...prev, ...list]));
            } else if (token && pageRows.length) {
                // 1) Backend-free paint of the whole window.
                const provisional = pageRows.map((row) => galleryIndexPhoto(row, token));
                setPhotos((prev) => (reset ? provisional : [...prev, ...provisional]));
                // 2) Enrich with full metadata in parallel chunks (first chunk =
                //    the top of the window, which is what's on screen). directMedia
                //    skips URL signing; each chunk lands as soon as it returns.
                await runWithLimit(chunk(pageFilenames, ENRICH_CHUNK), ENRICH_CONCURRENCY, async (names) => {
                    // A failed chunk is non-fatal: its tiles are already on screen
                    // from the sort index; they just keep the provisional metadata.
                    const res = await post<{ photos?: BackendPhoto[] }>('/api/photos/lookup-batch', { filenames: names, directMedia: true })
                        .catch(() => null);
                    if (!res) return;
                    const byFilename = new Map((res?.photos ?? []).map((p) => [p.filename, p]));
                    const enriched = new Map<string, Photo>();
                    for (const f of names) {
                        const b = byFilename.get(f);
                        if (b) enriched.set(f, mapPhoto(b, token));
                    }
                    const nameSet = new Set(names);
                    // lookup-batch may drop a filename deleted since the index build.
                    setPhotos((prev) => prev
                        .filter((p) => !nameSet.has(p.id) || enriched.has(p.id))
                        .map((p) => enriched.get(p.id) ?? p));
                });
            } else {
                // No token (proxy mode): same as before -- wait for lookup-batch.
                const lookups = await Promise.all(chunk(pageFilenames, PAGE_SIZE).map((names) =>
                    post<{ photos?: BackendPhoto[] }>('/api/photos/lookup-batch', { filenames: names })));
                const byFilename = new Map(lookups.flatMap((res) => res?.photos ?? []).map((p) => [p.filename, p]));
                const list = pageFilenames
                    .map((f) => byFilename.get(f))
                    .filter((p): p is BackendPhoto => Boolean(p))
                    .map((p) => mapPhoto(p, null));
                setPhotos((prev) => (reset ? list : [...prev, ...list]));
            }
        } catch {
            try {
                await fetchPhotosViaLegacyEndpoint(offset, reset, held);
            } catch {
                photoHasMoreRef.current = false;
                setHasMorePhotos(false);
            }
        } finally {
            photoLoadingRef.current = false;
            setPhotosLoading(false);
            // A filter/range change that arrived mid-fetch (see the busy guard
            // above) was dropped rather than applied -- run it now so the grid
            // ends up reflecting whatever is current, not whatever this fetch
            // started with.
            if (pendingResetRef.current) {
                pendingResetRef.current = false;
                void fetchPhotos(true);
            }
        }
    }, [applyServerPhotoTotal, fetchPhotosViaLegacyEndpoint]);

    // Queued (not called directly) so this doesn't race fetchTimeline below
    // for the same backend -- both used to fire in the same mount tick.
    // Interactive callers (loadMorePhotos, reloadPhotos, setCaptureRange,
    // the viewer-prefetch effect below) deliberately call fetchPhotos
    // directly, not through the queue -- scrolling/pagination needs to stay
    // immediate, not wait behind other boot/tab work. See the 2026-10-01
    // boot-request audit.
    useEffect(() => {
        void enqueueBackgroundRequest(() => fetchPhotos(true)).catch(() => {});
    }, [fetchPhotos]);

    const loadMorePhotos = useCallback(() => { void fetchPhotos(false); }, [fetchPhotos]);
    // A refresh (new index, finished job, pull to refresh) re-reads what is loaded, not just page one, so
    // tiles do not vanish and the scroll position holds.
    const reloadPhotos = useCallback(() => {
        keepWindowRef.current = true;
        void fetchPhotos(true);
    }, [fetchPhotos]);

    // Timeline summary (year/month/day counts) drives the gallery's date rail.
    const fetchTimeline = useCallback(async () => {
        try {
            const res = await get<TimelineSummary>('/photos/timeline');
            if (!res || typeof res !== 'object' || !res.years) return;
            setTimeline(res);
            const coverNames = new Set<string>();
            Object.values(res.years).forEach((year) => {
                if (year.coverFilename) coverNames.add(year.coverFilename);
                Object.values(year.months).forEach((month) => {
                    if (month.coverFilename) coverNames.add(month.coverFilename);
                });
            });
            if (!coverNames.size) return;
            const coverUrls = new Map<string, string>();
            const batches = await Promise.all(
                chunk(Array.from(coverNames), 500).map((names) => resolveThumbnailAccessUrls(names)),
            );
            batches.forEach((batch) => batch.forEach((url, filename) => coverUrls.set(filename, url)));
            Object.values(res.years).forEach((year) => {
                if (year.coverFilename) year.coverThumbnailUrl = coverUrls.get(year.coverFilename) || undefined;
                Object.values(year.months).forEach((month) => {
                    if (month.coverFilename) month.coverThumbnailUrl = coverUrls.get(month.coverFilename) || undefined;
                });
            });
            setTimeline((current) => (current === res ? { ...res, years: { ...res.years } } : current));
        } catch {
            // timeline rail simply stays hidden on failure
        }
    }, []);

    // Queued behind fetchPhotos above -- see that effect's comment.
    useEffect(() => {
        void enqueueBackgroundRequest(() => fetchTimeline()).catch(() => {});
    }, [fetchTimeline]);

    // Narrow the gallery to a capture-date window (from the timeline rail) and
    // re-fetch from the top. Passing null clears the window back to the full set.
    const setCaptureRange = useCallback((range: CaptureRange | null) => {
        captureRangeRef.current = range;
        setCaptureRangeState(range);
        keepWindowRef.current = false;
        photoOffsetRef.current = 0;
        photoHasMoreRef.current = true;
        void fetchPhotos(true);
    }, [fetchPhotos]);

    const setGalleryFilters = useCallback((filters: GalleryFilters) => {
        galleryFiltersRef.current = filters;
        setGalleryFiltersState(filters);
        keepWindowRef.current = false;
        photoOffsetRef.current = 0;
        photoHasMoreRef.current = true;
        void fetchPhotos(true);
    }, [fetchPhotos]);

    const setMediaFilter = useCallback((filter: MediaFilter) => {
        if (galleryFiltersRef.current.media === filter) return;
        setMediaFilterState(filter);
        setGalleryFilters({ ...galleryFiltersRef.current, media: filter });
    }, [setGalleryFilters]);

    const setGalleryRating = useCallback((rating: number) => {
        const next = Math.max(0, Math.min(5, Math.floor(Number(rating) || 0)));
        if (galleryFiltersRef.current.rating === next) return;
        setGalleryFilters({ ...galleryFiltersRef.current, rating: next });
    }, [setGalleryFilters]);

    const setGalleryLikedOnly = useCallback((likedOnly: boolean) => {
        if (galleryFiltersRef.current.likedOnly === likedOnly) return;
        setGalleryFilters({ ...galleryFiltersRef.current, likedOnly });
    }, [setGalleryFilters]);

    // `anchorFilename` (Show in Gallery) widens the page so it is guaranteed to
    // contain that photo even when its day holds more photos than one page.
    const jumpToGalleryDate = useCallback(async (date: string, anchorFilename?: string): Promise<string | null> => {
        const clean = String(date || '').trim();
        if (!/^\d{4}-\d{2}-\d{2}$/.test(clean)) return null;
        const endMs = new Date(`${clean}T23:59:59.999Z`).getTime();
        if (!Number.isFinite(endMs)) return null;
        if (photoLoadingRef.current) return null;

        captureRangeRef.current = null;
        setCaptureRangeState(null);
        keepWindowRef.current = false;
        photoOffsetRef.current = 0;
        photoHasMoreRef.current = true;
        photoLoadingRef.current = true;
        setPhotosLoading(true);

        try {
            const pageSize = pageSizeForCapacity(measureGridCapacity());
            const [sortIndex, token] = await Promise.all([
                withIndexRetry(getLocalSortIndex),
                getMediaToken().catch(() => null),
            ]);
            if (!sortIndex) throw new Error('sort index unavailable');

            const sorted = sortRowsForGallery(filterRowsForGallery(sortIndex, galleryFiltersRef.current));
            if (!sorted.length) {
                setPhotos([]);
                setTotalPhotos(0);
                photoHasMoreRef.current = false;
                setHasMorePhotos(false);
                return null;
            }
            let offset = sorted.findIndex((row) => rowCaptureTime(row) <= endMs);
            if (offset < 0) offset = sorted.length - 1;
            if (anchorFilename) {
                const anchorAt = sorted.findIndex((row) => row.filename === anchorFilename);
                if (anchorAt >= 0 && (anchorAt < offset || anchorAt >= offset + pageSize)) offset = anchorAt;
            }
            const pageRows = sorted.slice(offset, offset + pageSize);
            const pageFilenames = pageRows.map((row) => row.filename);
            const target = pageRows[0]?.filename ?? null;
            windowStartRef.current = offset;
            photoOffsetRef.current = offset + pageFilenames.length;
            photoHasMoreRef.current = offset + pageFilenames.length < sorted.length;
            setHasMorePhotos(photoHasMoreRef.current);
            applyServerPhotoTotal(sorted.length);

            if (pageRows.every((row) => row.gallery)) {
                setPhotos(pageRows.map((row) => galleryIndexPhoto(row, token)));
            } else if (token && pageRows.length) {
                setPhotos(pageRows.map((row) => galleryIndexPhoto(row, token)));
                await runWithLimit(chunk(pageFilenames, ENRICH_CHUNK), ENRICH_CONCURRENCY, async (names) => {
                    const res = await post<{ photos?: BackendPhoto[] }>('/api/photos/lookup-batch', { filenames: names, directMedia: true })
                        .catch(() => null);
                    if (!res) return;
                    const byFilename = new Map((res?.photos ?? []).map((p) => [p.filename, p]));
                    const enriched = new Map<string, Photo>();
                    for (const f of names) {
                        const b = byFilename.get(f);
                        if (b) enriched.set(f, mapPhoto(b, token));
                    }
                    const nameSet = new Set(names);
                    setPhotos((prev) => prev
                        .filter((p) => !nameSet.has(p.id) || enriched.has(p.id))
                        .map((p) => enriched.get(p.id) ?? p));
                });
            } else {
                const lookupRes = pageFilenames.length
                    ? await post<{ photos?: BackendPhoto[] }>('/api/photos/lookup-batch', { filenames: pageFilenames })
                    : { photos: [] };
                const byFilename = new Map((lookupRes?.photos ?? []).map((p) => [p.filename, p]));
                setPhotos(pageFilenames
                    .map((f) => byFilename.get(f))
                    .filter((p): p is BackendPhoto => Boolean(p))
                    .map((p) => mapPhoto(p, null)));
            }
            return target;
        } catch {
            try {
                const filters = galleryFiltersRef.current;
                const token = getCachedMediaToken();
                const pageSize = token ? pageSizeForCapacity(measureGridCapacity()) : PAGE_SIZE;
                const res = await get<{ offset?: number; filename?: string; total?: number; indexBuilding?: boolean; indexPartial?: boolean }>(
                    `/photos/date-position?date=${encodeURIComponent(clean)}${filters.rating > 0 ? `&minRating=${filters.rating}` : ''}${filters.likedOnly ? '&minLikes=1' : ''}${filters.media !== 'all' ? `&media=${filters.media}` : ''}`,
                );
                reportIndexBuilding('gallery', Boolean(res?.indexBuilding || res?.indexPartial));
                if (typeof res?.total === 'number' && res.total <= 0) {
                    setPhotos([]);
                    setTotalPhotos(0);
                    photoHasMoreRef.current = false;
                    setHasMorePhotos(false);
                    return null;
                }
                const offset = Math.max(0, Number(res?.offset) || 0);
                await fetchPhotosViaLegacyEndpoint(offset, true);
                photoHasMoreRef.current = offset + pageSize < (res?.total ?? photoOffsetRef.current);
                setHasMorePhotos(photoHasMoreRef.current);
                return res?.filename ?? null;
            } catch {
                return null;
            }
        } finally {
            photoLoadingRef.current = false;
            setPhotosLoading(false);
        }
    }, [applyServerPhotoTotal, fetchPhotosViaLegacyEndpoint]);

    // The id sequence a gallery-backed viewer slides through: the loaded photos
    // in the current media filter. It grows as more pages load.
    const galleryViewerIds = useMemo(() => {
        const list = mediaFilter === 'all'
            ? photos
            : mediaFilter === 'live'
                ? photos.filter((p) => Boolean(p.liveClip))
                : photos.filter((p) => (mediaFilter === 'video' ? isVideoFilename(p.filename) : !isVideoFilename(p.filename)));
        return list.map((p) => p.id);
    }, [photos, mediaFilter]);

    // Keep an open gallery-backed viewer in sync as newly-loaded photos arrive,
    // so the user can keep sliding past what was loaded when they opened it.
    useEffect(() => {
        setViewer((prev) => {
            if (!prev || !prev.extendable || prev.ids.length === galleryViewerIds.length) return prev;
            return { ...prev, ids: galleryViewerIds };
        });
    }, [galleryViewerIds]);

    // Prefetch the next page once the viewer nears the end of the loaded ids.
    useEffect(() => {
        if (!viewer?.extendable) return;
        if (viewer.index >= viewer.ids.length - 3 && photoHasMoreRef.current && !photoLoadingRef.current) {
            void fetchPhotos(false);
        }
    }, [viewer?.extendable, viewer?.index, viewer?.ids.length, fetchPhotos]);

    const dismissToast = useCallback((id: string) => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
        const timer = toastTimers.current[id];
        if (timer) {
            window.clearTimeout(timer);
            delete toastTimers.current[id];
        }
    }, []);

    const toast = useCallback(
        (message: string, actionLabel?: string, onAction?: () => void, tone: 'info' | 'error' = 'info') => {
            // Confirmations ("Album renamed") show briefly and aren't saved, so the
            // bell holds only what's worth reading again. Problems go to the bell.
            if (tone === 'error' && publishNotification(message, '', actionLabel && onAction ? { label: actionLabel, onClick: onAction } : undefined)) return;
            const id = nextId();
            setToasts((prev) => [...prev, { id, message, actionLabel, onAction, tone }]);
            toastTimers.current[id] = window.setTimeout(() => {
                setToasts((prev) => prev.filter((t) => t.id !== id));
                delete toastTimers.current[id];
                // Errors linger a little longer so a failure isn't missed.
            }, tone === 'error' ? 6500 : 4200);
        },
        [],
    );

    // In-flight message ("Creating album…") that stays up until the action settles, so
    // the gap before the outcome toast is never silent. Returns the closer; the
    // timer is a backstop for an action that never resolves.
    const pendingToast = useCallback((message: string): (() => void) => {
        const id = nextId();
        setToasts((prev) => [...prev, { id, message, tone: 'info' }]);
        const close = () => {
            const timer = toastTimers.current[id];
            if (timer) {
                window.clearTimeout(timer);
                delete toastTimers.current[id];
            }
            setToasts((prev) => prev.filter((t) => t.id !== id));
        };
        toastTimers.current[id] = window.setTimeout(close, 60000);
        return close;
    }, []);

    const navigate = useCallback((page: PageId, params: RouteParams = {}) => {
        setRoute({ page, params });
        setSelection([]);
        setSelectModeState(false);
        setViewer(null);
        window.scrollTo(0, 0);
        // Pushed (not replaced) so the browser's back button steps through
        // in-app navigation too, matching the address bar to whatever a
        // refresh should restore. A no-op push (e.g. re-navigating to the
        // same album) would otherwise pile up a duplicate history entry.
        const next = `${window.location.pathname}${routeToSearch({ page, params })}`;
        if (`${window.location.pathname}${window.location.search}` !== next) {
            // Leaving from inside the viewer: reuse its history entry rather
            // than leaving a dead "viewer open" step behind the new page.
            if (isViewerHistoryEntry()) window.history.replaceState(null, '', next);
            else window.history.pushState(null, '', next);
        }
        viewerOpenRef.current = false;
    }, []);

    // Back/forward: resync in-memory route state from the URL the browser
    // just navigated to, instead of only ever moving forward via navigate().
    useEffect(() => {
        const onPopState = () => {
            // Our own history.back() from closeViewer: the viewer is already shut.
            if (closingViewerRef.current) { closingViewerRef.current = false; return; }
            // Back while the viewer is open closes the viewer and nothing else --
            // the page underneath (its zoom, scroll and filters) stays as it was.
            if (viewerOpenRef.current) {
                viewerOpenRef.current = false;
                setViewer(null);
                return;
            }
            setRoute(searchToRoute(window.location.search));
            setSelection([]);
            setSelectModeState(false);
            setViewer(null);
        };
        window.addEventListener('popstate', onPopState);
        return () => window.removeEventListener('popstate', onPopState);
    }, []);

    // A stopped library can't be changed, so there is nothing to select photos for.
    const toggleSelect = useCallback((id: string) => {
        if (isReadOnly()) return;
        setSelection((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
    }, []);
    const selectMany = useCallback((ids: string[]) => { if (!isReadOnly()) setSelection(ids); }, []);
    // Turning select mode off also drops the current selection; turning it on
    // just reveals the checkboxes.
    const setSelectMode = useCallback((on: boolean) => {
        if (on && isReadOnly()) { toast(READ_ONLY_MESSAGE); return; }
        setSelectModeState(on);
        if (!on) setSelection([]);
    }, [toast]);
    const clearSelection = useCallback(() => { setSelection([]); setSelectModeState(false); }, []);

    // The open viewer owns one history entry (same URL), so the browser's or
    // phone's Back closes the photo instead of leaving the page under it.
    const openViewer = useCallback((ids: string[], index: number, opts?: { extendable?: boolean }) => {
        if (!viewerOpenRef.current) {
            viewerOpenRef.current = true;
            window.history.pushState({ [VIEWER_HISTORY_KEY]: true }, '', `${window.location.pathname}${window.location.search}`);
        }
        setViewer({ ids, index, extendable: opts?.extendable });
    }, []);
    const closeViewer = useCallback(() => setViewer(null), []);
    // However the viewer closed (Back button, Escape, a deletion emptying it,
    // a page change), drop its history entry so the next Back leaves the page.
    useEffect(() => {
        if (viewer || !viewerOpenRef.current) return;
        viewerOpenRef.current = false;
        if (isViewerHistoryEntry()) {
            closingViewerRef.current = true;
            window.history.back();
        }
    }, [viewer]);
    const viewerStep = useCallback((delta: number) => {
        setViewer((prev) => {
            if (!prev) return prev;
            const index = Math.min(prev.ids.length - 1, Math.max(0, prev.index + delta));
            return { ...prev, index };
        });
    }, []);

    // "Show in Gallery": land the gallery on a photo and open the viewer on it
    // inside the gallery's own (swipeable, extendable) sequence. If the photo is
    // not on a loaded page -- it may be thousands deep -- the sort index tells us
    // its capture date and the gallery is reloaded from there
    // (jumpToGalleryDate), never by paging forward until it happens to load.
    // Filters that would hide it are cleared. Only when the index cannot place
    // the photo do we fall back to an exact /photos/lookup and a one-item viewer.
    const pendingFocusRef = useRef<string | null>(null);
    const focusPhoto = useCallback(async (filename: string): Promise<void> => {
        const loadedIndex = galleryViewerIds.indexOf(filename);
        if (loadedIndex >= 0) {
            openViewer(galleryViewerIds, loadedIndex, { extendable: true });
            return;
        }
        const standalone = () => {
            openViewer([filename], 0);
            void get<{ photo?: BackendPhoto }>(`/photos/lookup/${encodeURIComponent(filename)}`)
                .then((res) => {
                    if (res?.photo) registerPhotos([mapPhoto(res.photo)]);
                })
                .catch(() => { /* viewer will show its own empty/loading state */ });
        };
        try {
            const sortIndex = await withIndexRetry(getLocalSortIndex);
            const row = sortIndex?.find((r) => r.filename === filename);
            if (!row) { standalone(); return; }
            // Let an in-flight load finish; a jump is refused while one runs.
            for (let i = 0; i < 50 && photoLoadingRef.current; i += 1) {
                await new Promise((resolve) => setTimeout(resolve, 100));
            }
            if (!filterRowsForGallery([row], galleryFiltersRef.current).length || captureRangeRef.current) {
                const cleared: GalleryFilters = { rating: 0, likedOnly: false, media: 'all' };
                galleryFiltersRef.current = cleared;
                setGalleryFiltersState(cleared);
                setMediaFilterState('all');
                captureRangeRef.current = null;
                setCaptureRangeState(null);
            }
            const iso = row.captureDate ? new Date(row.captureDate).toISOString().slice(0, 10) : '1970-01-01';
            pendingFocusRef.current = filename;
            const landed = await jumpToGalleryDate(iso, filename);
            if (!landed && pendingFocusRef.current === filename) {
                pendingFocusRef.current = null;
                standalone();
            }
        } catch {
            pendingFocusRef.current = null;
            standalone();
        }
    }, [galleryViewerIds, openViewer, registerPhotos, jumpToGalleryDate]);

    // Open the viewer once the jump's page has landed with the target in it.
    useEffect(() => {
        const target = pendingFocusRef.current;
        if (!target) return;
        const index = galleryViewerIds.indexOf(target);
        if (index < 0) return;
        pendingFocusRef.current = null;
        openViewer(galleryViewerIds, index, { extendable: true });
    }, [galleryViewerIds, openViewer]);

    // Minimal rendering of a pending-create receipt until the index confirms
    // the real row (see reconcileAlbumCreateReceipts/applyAlbumOperationOverlay).
    const albumFromCreateReceipt = useCallback((receipt: AlbumCreateReceipt): Album => ({
        id: receipt.id,
        name: receipt.draft.name,
        photoCount: receipt.draft.photoCount,
        coverThumbnailUrl: receipt.draft.coverThumbnailUrl,
        updatedAt: receipt.draft.updatedAt,
    }), []);

    // Primary path: the whole-library albums index (see localAlbumsIndex.ts),
    // downloaded once per session -- covers picked from the sort index, not
    // list_albums's whole-library scan. Falls back to the legacy GET /albums
    // on any failure (cold index, network error) so the page never breaks.
    const fetchAlbumsViaLegacyEndpoint = useCallback(async () => {
        // Same scoped fresh-read observation as the server-paged photo/people
        // fallbacks (see fetchPhotosViaLegacyEndpoint): without registering a
        // read token here, an acknowledged name receipt stays passive forever
        // and this fallback keeps masking a later rename from another client.
        const scope = pendingEditScope();
        const tokens = pendingEditReadTokens(scope);
        const createTokens = albumCreateReadTokens(scope);
        const res = await get<{ albums?: Album[] }>('/albums');
        if (scope !== pendingEditScope()) return;
        const sourceRows = Array.isArray(res?.albums) ? res.albums : [];
        // A source read can refresh the draft, but must retain the receipt:
        // the next index may still predate this album or this newer state.
        observeAlbumSourceRows(sourceRows, createTokens, scope);
        // Observe scalar read evidence, but feed only raw server fields into
        // whole-row revision reconciliation. Optimistic values are applied last.
        sourceRows.forEach(album => applyPendingEdits('album', album.id, album, undefined, scope, tokens));
        setAlbums(applyAlbumOperationOverlay(sourceRows, albumFromCreateReceipt)
            .map(album => applyPendingEdits('album', album.id, album)));
        schedulePendingEditsReconciliation();
    }, [albumFromCreateReceipt]);

    const loadAlbums = useCallback(async () => {
        const hasCachedAlbums = albumsLoadedAtRef.current !== null;
        // Keep even a successfully loaded empty list visible during revalidation.
        if (!hasCachedAlbums) setAlbumsLoading(true);
        try {
            // Only a genuinely cold visit waits for a just-started index build.
            // Warm refreshes fall back immediately rather than repeating 6s of sleeps.
            const rows = await (hasCachedAlbums ? getLocalAlbumsIndex({ raw: true }) : withIndexRetry(() => getLocalAlbumsIndex({ raw: true })));
            if (!rows) {
                throw new Error('albums index unavailable');
            }
            const coverFilenames = rows.map((r) => r.coverFilename).filter(Boolean);
            // Covers resolve from the sort index's thumbnail blob names + the one container
            // token: no backend call, and the same URL the gallery uses, so the browser
            // cache serves a thumbnail already loaded there. Only covers the sort index
            // can't name (older rows, other formats) fall back to the per-photo batch call.
            const [coverSortRows, coverToken] = await Promise.all([
                getLocalSortIndex().catch(() => null),
                getMediaToken().catch(() => null),
            ]);
            const thumbByName = new Map<string, string>();
            (coverSortRows ?? []).forEach((r) => { if (r.thumb) thumbByName.set(r.filename, r.thumb); });
            const covers = new Map<string, string>();
            const needBatch: string[] = [];
            coverFilenames.forEach((filename) => {
                // Cards are a couple of hundred pixels wide: the thumbnail (a 400 px tile)
                // loads in a fraction of the time of a 2048 px preview, and is usually already cached
                // from the gallery. The album page swaps in the preview for its wide banner.
                const direct = coverToken
                    ? thumbnailUrlForBlob(thumbByName.get(filename), coverToken)
                        || previewUrlForBlob(getCachedSortPreview(filename) || thumbByName.get(filename), coverToken)
                    : '';
                if (direct) covers.set(filename, direct); else needBatch.push(filename);
            });
            if (needBatch.length) {
                (await resolveThumbnailAccessUrls(needBatch)).forEach((url, filename) => covers.set(filename, url));
            }
            const mapped: Album[] = rows.map((r) => ({
                id: r.albumId,
                name: r.name,
                photoCount: r.photoCount,
                updatedAt: r.updatedAt,
                coverThumbnailUrl: r.coverFilename ? covers.get(r.coverFilename) || undefined : undefined,
                ...(r.coverFilename ? { coverFilename: r.coverFilename } : {}),
                isPublic: r.isPublic,
                publicUrl: r.publicUrl || undefined,
                publicExpiresAt: r.publicExpiresAt || undefined,
                hasAccessCode: r.hasAccessCode,
                isExpired: r.isExpired,
            }));
            // Reconcile raw source fields first. Scalar optimistic edits must
            // never become the creation receipt's confirmed baseline.
            const withCreateOverlay = applyAlbumOperationOverlay(mapped, albumFromCreateReceipt)
                .map(album => applyPendingEdits('album', album.id, album));
            setAlbums(withCreateOverlay);
            albumsLoadedAtRef.current = Date.now();
        } catch {
            try {
                await fetchAlbumsViaLegacyEndpoint();
                albumsLoadedAtRef.current = Date.now();
            } catch {
                // leave the current list in place on transient failures
            }
        } finally {
            setAlbumsLoading(false);
        }
    }, [fetchAlbumsViaLegacyEndpoint, albumFromCreateReceipt]);

    const fetchAlbums = useCallback((force = false): Promise<void> => {
        if (albumsFetchRef.current) {
            // A mutation/index-ready event during a read must get one fresh pass
            // afterwards; ordinary overlapping tab visits just share the read.
            if (force) albumsRefreshPendingRef.current = true;
            return albumsFetchRef.current;
        }
        if (!force && albumsLoadedAtRef.current !== null
            && Date.now() - albumsLoadedAtRef.current < 60000) {
            return Promise.resolve();
        }
        const request = (async () => {
            do {
                albumsRefreshPendingRef.current = false;
                await loadAlbums();
            } while (albumsRefreshPendingRef.current);
        })().finally(() => { albumsFetchRef.current = null; });
        albumsFetchRef.current = request;
        return request;
    }, [loadAlbums]);

    const reloadAlbums = useCallback(() => { void fetchAlbums(true); }, [fetchAlbums]);

    // A large rate or date runs as a server job. The edits stay pending while it runs and are settled when it ends:
    // confirmed for the photos it saved, rolled back for the ones the server names as failed.
    const trackMetadataJob = useCallback((
        jobId: string,
        edits: ReturnType<typeof beginPendingEdit>[],
        ids: string[],
        label: string,
        text: { done: string; some: (saved: number) => string; failed: string },
        rollBack: (failedIds: string[]) => void,
        afterEnd: () => void,
    ) => {
        trackJob(jobId, {
            label,
            onSettled: (view) => {
                const sameScope = edits[0]?.scope === pendingEditScope();
                const settleEdits = (failed: Set<string>) => edits.forEach((edit, index) => {
                    if (failed.has(ids[index])) rollbackPendingEdit(edit); else confirmPendingEdit(edit);
                });
                if (view.status === 'failed') {
                    settleEdits(new Set(ids));
                    if (sameScope) { rollBack(ids); toast(text.failed, undefined, undefined, 'error'); }
                    return;
                }
                if (!(view.failedItems ?? 0)) {
                    settleEdits(new Set());
                    if (sameScope) { toast(text.done); afterEnd(); }
                    return;
                }
                void (view.hasFailedList ? fetchFailedItems(view.jobId) : Promise.resolve([] as string[])).then((failedIds) => {
                    settleEdits(new Set(failedIds));
                    if (!sameScope) return;
                    if (failedIds.length) rollBack(failedIds); else reloadPhotos();
                    toast(text.some(Math.max(0, ids.length - (view.failedItems ?? 0))), undefined, undefined, 'error');
                    afterEnd();
                });
            },
        });
    }, [toast, reloadPhotos]);

    // Rating/liking a photo can change which photo is an album's auto-picked
    // cover (backend picks the highest-rated/most-liked photo in the album),
    // so reload albums after either succeeds to pick up any new cover.
    const ratePhotos = useCallback(
        (ids: string[], rating: number) => {
            if (!ids.length) return;
            const set = new Set(ids);
            const prevRatings = new Map(photos.filter((p) => set.has(p.id)).map((p) => [p.id, p.rating]));
            setPhotos((prev) => prev.map((p) => (set.has(p.id) ? { ...p, rating } : p)));
            // Keep the local sort-index in step so a re-sort/re-scroll this
            // session reflects the new rating immediately, without waiting on
            // the backend's independent sort-index manifest to catch up.
            const edits = ids.map(id => beginPendingEdit('photo', id, { rating }));
            void savePendingEdits(edits, () => post<{ rated: string[]; status?: string; jobId?: string }>('/photos/rate-multiple', { filenames: ids, rating }))
                .then((result) => {
                    if (result.status === 'queued' && result.jobId) {
                        // The server rates a large selection in the background. The edits stay pending until the job ends.
                        trackMetadataJob(result.jobId, edits, ids, `Rating ${plural(ids.length, 'photo')}…`, {
                            done: `Rated ${plural(ids.length, 'photo')}`,
                            some: (ok) => `Rated ${ok} of ${plural(ids.length, 'photo')}`,
                            failed: 'Couldn’t save the rating',
                        }, (failedIds) => {
                            setPhotos(prev => prev.map(photo => failedIds.includes(photo.id)
                                ? applyPendingEdits('photo', photo.id, { ...photo, rating: prevRatings.get(photo.id) ?? photo.rating })
                                : photo));
                            invalidateLocalSortIndex();
                        }, () => { invalidateLocalAlbumsIndex(); reloadAlbums(); });
                        return;
                    }
                    const saved = new Set(result.rated || []);
                    edits.forEach((edit, index) => {
                        if (saved.has(ids[index])) confirmPendingEdit(edit);
                        else rollbackPendingEdit(edit);
                    });
                    if (edits[0]?.scope !== pendingEditScope()) return;
                    const failed = new Set(ids.filter(id => !saved.has(id)));
                    if (failed.size) {
                        setPhotos(prev => prev.map(photo => failed.has(photo.id)
                            ? applyPendingEdits('photo', photo.id, { ...photo, rating: prevRatings.get(photo.id) ?? photo.rating })
                            : photo));
                        invalidateLocalSortIndex();
                        toast('Some ratings could not be saved', undefined, undefined, 'error');
                    }
                    requestJobPoll();
                    invalidateLocalAlbumsIndex();
                    reloadAlbums();
                })
                .catch(() => {
                    edits.forEach(edit => rollbackPendingEdit(edit));
                    if (edits[0]?.scope !== pendingEditScope()) return;
                    setPhotos((prev) => prev.map((p) => (prevRatings.has(p.id) ? applyPendingEdits('photo', p.id, { ...p, rating: prevRatings.get(p.id)! }) : p)));
                    invalidateLocalSortIndex();
                    toast('Couldn’t save rating', undefined, undefined, 'error');
                });
        },
        [photos, toast, reloadAlbums, trackMetadataJob],
    );

    // A date set by hand wins over everything the file carries (see ordering_utils.metadata_capture_source).
    // Photos are only re-placed in the grid by the next reload, so one is requested once the save lands.
    const setPhotoDate = useCallback(
        (ids: string[], date: string) => {
            if (!ids.length) return;
            const set = new Set(ids);
            const captured = `${date}T12:00:00`;
            const wall = captureWallClock(captured);
            const previous = new Map(photos.filter((p) => set.has(p.id)).map((p) => [p.id, p]));
            const dated = (p: Photo, captureDate: string | null | undefined, dateSource: Photo['dateSource']): Photo => {
                const day = captureWallClock(captureDate ?? null);
                return {
                    ...p, captureDate, dateSource,
                    dateLabel: day ? `${MONTHS[day.getMonth()]} ${day.getDate()}, ${day.getFullYear()}` : 'Undated',
                    year: day ? day.getFullYear() : 0,
                };
            };
            if (!wall) { toast('That date isn’t valid', undefined, undefined, 'error'); return; }
            setPhotos((prev) => prev.map((p) => (set.has(p.id) ? dated(p, captured, 'user') : p)));
            const edits = ids.map((id) => beginPendingEdit('photo', id, { captureDate: captured, dateSource: 'user' }));
            const restore = () => setPhotos((prev) => prev.map((p) => {
                const before = previous.get(p.id);
                return before ? applyPendingEdits('photo', p.id, dated(p, before.captureDate, before.dateSource)) : p;
            }));
            void savePendingEdits(edits, () => post<{ updated: string[]; status?: string; jobId?: string }>('/photos/set-capture-date', { filenames: ids, date }))
                .then((result) => {
                    if (result.status === 'queued' && result.jobId) {
                        // The server dates a large selection in the background. The edits stay pending until the job ends.
                        trackMetadataJob(result.jobId, edits, ids, `Setting the date on ${plural(ids.length, 'photo')}…`, {
                            done: `Dated ${plural(ids.length, 'photo')}`,
                            some: (ok) => `Dated ${ok} of ${plural(ids.length, 'photo')}`,
                            failed: 'Couldn’t save the date',
                        }, () => { restore(); invalidateLocalSortIndex(); }, () => {
                            invalidateLocalSortIndex();
                            invalidateLocalAlbumsIndex();
                            reloadPhotos();
                        });
                        return;
                    }
                    const saved = new Set(result.updated || []);
                    edits.forEach((edit, index) => {
                        if (saved.has(ids[index])) confirmPendingEdit(edit);
                        else rollbackPendingEdit(edit);
                    });
                    if (edits[0]?.scope !== pendingEditScope()) return;
                    if (ids.some((id) => !saved.has(id))) {
                        restore();
                        toast('Some dates could not be saved', undefined, undefined, 'error');
                    }
                    invalidateLocalSortIndex();
                    invalidateLocalAlbumsIndex();
                    if (saved.size) { toast(saved.size === 1 ? 'Date saved' : `Dated ${saved.size} photos`); reloadPhotos(); }
                })
                .catch(() => {
                    edits.forEach((edit) => rollbackPendingEdit(edit));
                    if (edits[0]?.scope !== pendingEditScope()) return;
                    restore();
                    toast('Couldn’t save the date', undefined, undefined, 'error');
                });
        },
        [photos, toast, reloadPhotos, trackMetadataJob],
    );

    const toggleLike = useCallback(
        (id: string) => {
            const current = photos.find((p) => p.id === id);
            const nextLiked = !current?.liked;
            const prevLikes = current?.likes ?? 0;
            const optimisticLikes = Math.max(0, prevLikes + (nextLiked ? 1 : -1));
            setPhotos((prev) => prev.map((p) => (p.id === id ? { ...p, liked: nextLiked, likes: optimisticLikes } : p)));
            const edit = beginPendingEdit('photo', id, { likes: optimisticLikes, liked: nextLiked });
            void savePendingEdits([edit], () => post<{ liked?: boolean; likes?: number }>(`/photos/${encodeURIComponent(id)}/like`, { liked: nextLiked }))
                .then((res) => {
                    requestJobPoll();
                    const likes = res.likes ?? optimisticLikes;
                    confirmPendingEdit(edit, { likes, liked: res.liked ?? nextLiked });
                    if (edit.scope !== pendingEditScope()) return;
                    setPhotos((prev) => prev.map((p) => (p.id === id
                        ? applyPendingEdits('photo', p.id, { ...p, liked: res.liked ?? nextLiked, likes })
                        : p)));
                    invalidateLocalAlbumsIndex();
                    reloadAlbums();
                })
                .catch(() => {
                    rollbackPendingEdit(edit);
                    if (edit.scope !== pendingEditScope()) return;
                    setPhotos((prev) => prev.map((p) => (p.id === id
                        ? applyPendingEdits('photo', p.id, { ...p, liked: Boolean(current?.liked), likes: prevLikes })
                        : p)));
                    invalidateLocalSortIndex();
                    toast('Couldn’t update like', undefined, undefined, 'error');
                });
        },
        [photos, toast, reloadAlbums],
    );

    // Persist a manual rotation into every client-side photo collection so the
    // gallery grid, an already-open viewer, and any later reopen of the photo
    // all reflect it. The backend doesn't bake manual rotation into the served
    // preview/thumbnail (only EXIF orientation), so the absolute `rotation`
    // value stored here is what the viewer/grid apply as a CSS transform.
    const applyPhotoRotation = useCallback((filename: string, rotation: number) => {
        const norm = ((rotation % 360) + 360) % 360;
        const patch = (p: Photo): Photo => (p.id === filename && p.rotation !== norm ? { ...p, rotation: norm } : p);
        setPhotos((prev) => prev.map(patch));
        setAlbumPhotos((prev) => {
            const next: Record<string, Photo[]> = {};
            for (const [id, list] of Object.entries(prev)) next[id] = list.map(patch);
            return next;
        });
        setPersonPhotos((prev) => {
            const next: Record<string, Photo[]> = {};
            for (const [id, list] of Object.entries(prev)) next[id] = list.map(patch);
            return next;
        });
        setExtraPhotos((prev) => {
            const existing = prev[filename];
            if (!existing || existing.rotation === norm) return prev;
            return { ...prev, [filename]: { ...existing, rotation: norm } };
        });
    }, []);

    // Tracks the rotation transaction chain per photo, same shape/reasoning as
    // personNameEditsRef: `previous` lets an overlapping failure walk back
    // past other failed attempts to the last value that actually saved,
    // instead of reapplying whichever optimistic value the caller happened
    // to capture (that value is only correct for the first edit in a chain --
    // a later overlapping edit captures an already-optimistic, possibly
    // never-saved, predecessor). `baseline` carries the rotation from before
    // the whole chain started forward through every edit in it, same reason
    // personNameEdit.serverName does: once the chain's walk-back runs off the
    // end (every edit failed), the true pre-chain value is what must be
    // restored, not whatever optimistic rotation a later edit captured.
    type RotationEdit = { rotation: number; failed?: boolean; scope: string; previous?: RotationEdit; baseline: number };
    const rotationEditsRef = useRef(new Map<string, RotationEdit>());

    // Enrolled in the same begin/save/confirm/rollback journal as rating/like
    // edits (see ratePhotos above) -- the sort index's patched row must only
    // become an authoritative receipt once the backend write actually
    // succeeds. Confirming it on the optimistic apply (as applyPhotoRotation
    // used to do directly) let a reconciliation race adopt the pre-rotation
    // value from the backend while this save was still in flight.
    const savePhotoRotation = useCallback((filename: string, rotation: number, previous: number) => {
        const norm = ((rotation % 360) + 360) % 360;
        const scope = pendingEditScope();
        const previousEdit = rotationEditsRef.current.get(filename);
        const baseline = previousEdit ? previousEdit.baseline : previous;
        const rotationEdit: RotationEdit = { rotation: norm, scope, previous: previousEdit, baseline };
        rotationEditsRef.current.set(filename, rotationEdit);
        const edit = beginPendingEdit('photo', filename, { rotation: norm });
        void savePendingEdits([edit], () => setPhotoRotation(filename, norm))
            .then(() => {
                confirmPendingEdit(edit);
                rotationEdit.previous = undefined;
                // Unlike a plain POST wrapper, a confirmed rotation can only be
                // observed once the backend's index/thumbnail rebuild for it
                // publishes -- nudge the same bounded recovery path rating/
                // like/rename use instead of relying on an already-idle poller.
                if (edit.scope === pendingEditScope()) requestJobPoll();
            })
            .catch(() => {
                rollbackPendingEdit(edit);
                rotationEdit.failed = true;
                if (edit.scope !== pendingEditScope() || rotationEditsRef.current.get(filename) !== rotationEdit) return;
                let restore = rotationEdit.previous;
                while (restore?.failed) restore = restore.previous;
                const restoredRotation = restore ? restore.rotation : rotationEdit.baseline;
                if (restore) rotationEditsRef.current.set(filename, restore);
                else rotationEditsRef.current.delete(filename);
                // Route through the journal overlay rather than applying
                // restoredRotation directly: reconciliation may have since
                // confirmed a newer authoritative rotation for this photo
                // while this save was in flight; keep that over our fallback.
                applyPhotoRotation(filename, applyPendingEdits('photo', filename, { rotation: restoredRotation }).rotation);
                invalidateLocalSortIndex();
                toast('Couldn’t save rotation', undefined, undefined, 'error');
            });
    }, [applyPhotoRotation, toast]);

    const adjustPeopleCountsForPhotos = useCallback((list: Photo[], delta: number) => {
        const counts = new Map<string, number>();
        for (const photo of list) {
            const personIds = Array.from(new Set(photo.personIds ?? []));
            for (const personId of personIds) counts.set(personId, (counts.get(personId) ?? 0) + delta);
        }
        if (!counts.size) return;
        counts.forEach((change, personId) => {
            const current = peopleFaceCountsRef.current.get(personId);
            if (current === undefined) return;
            const next = Math.max(0, current + change);
            peopleFaceCountsRef.current.set(personId, next);
            const ceiling = peopleFaceCountCeilingsRef.current.get(personId);
            if (change < 0) {
                peopleFaceCountCeilingsRef.current.set(personId, ceiling === undefined ? next : Math.min(ceiling, next));
            } else if (ceiling !== undefined) {
                peopleFaceCountCeilingsRef.current.set(personId, ceiling + change);
            }
        });
        const patch = (person: Person): Person => {
            const change = counts.get(person.id) ?? 0;
            if (!change) return person;
            return { ...person, faceCount: Math.max(0, (person.faceCount ?? 0) + change) };
        };
        setPeople((prev) => prev.map(patch).filter((p) => p.name || (p.faceCount ?? 0) > 0));
        setExtraPeople((prev) => {
            let changed = false;
            const next: Record<string, Person> = {};
            for (const [id, person] of Object.entries(prev)) {
                const patched = patch(person);
                if (patched !== person) changed = true;
                if (patched.name || (patched.faceCount ?? 0) > 0) next[id] = patched;
            }
            return changed ? next : prev;
        });
    }, []);

    const reconcilePersonFaceCount = useCallback((person: Person): Person => {
        const serverCount = Math.max(0, person.faceCount ?? 0);
        const ceiling = peopleFaceCountCeilingsRef.current.get(person.id);
        if (ceiling === undefined || serverCount <= ceiling) {
            if (ceiling !== undefined) peopleFaceCountCeilingsRef.current.delete(person.id);
            peopleFaceCountsRef.current.set(person.id, serverCount);
            return person;
        }
        peopleFaceCountsRef.current.set(person.id, ceiling);
        return { ...person, faceCount: ceiling };
    }, []);

    const removeFromEverywhere = useCallback((ids: string[]) => {
        const set = new Set(ids);
        removeJustUploaded(ids);
        setPhotos((prev) => prev.filter((p) => !set.has(p.id)));
        setExtraPhotos((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const id of ids) {
                if (id in next) {
                    delete next[id];
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
        // Albums are server-managed (deletion cascades server-side); just prune
        // the client-side album-photos cache so open albums reflect the removal,
        // and take the same photos off each album's count so the header agrees.
        const removedPerAlbum = new Map<string, number>();
        for (const [albumId, list] of Object.entries(albumPhotosRef.current)) {
            const gone = list.filter((p) => set.has(p.id)).length;
            if (gone) removedPerAlbum.set(albumId, gone);
        }
        if (removedPerAlbum.size) {
            setAlbums((prev) => prev.map((a) => (removedPerAlbum.has(a.id) ? { ...a, photoCount: Math.max(0, a.photoCount - removedPerAlbum.get(a.id)!) } : a)));
        }
        setAlbumPhotos((prev) => {
            const next: Record<string, Photo[]> = {};
            for (const [albumId, list] of Object.entries(prev)) {
                next[albumId] = list.filter((p) => !set.has(p.id));
            }
            return next;
        });
        setPersonPhotos((prev) => {
            const next: Record<string, Photo[]> = {};
            for (const [personId, list] of Object.entries(prev)) {
                next[personId] = list.filter((p) => !set.has(p.id));
            }
            return next;
        });
    }, []);

    // The /photos/delete request still in flight for each id. A restore waits
    // for it: Recently Deleted lists a photo the moment it's deleted, and a
    // restore that reached the server first would be undone by the delete
    // landing after it, leaving the photo in the trash.
    const pendingDeletesRef = useRef(new Map<string, Promise<unknown>>());

    const restorePhotos = useCallback((ids: string[]) => {
        if (!ids.length) return;
        clearLocalSortIndexRemovals(ids);
        const set = new Set(ids);
        // Optimistically move the photos back from the local trash cache; roll
        // back if the server rejects the restore. Read through the ref so a
        // restore right after a delete sees what that delete just trashed.
        const trashed = trashRef.current.filter((t) => set.has(t.photo.id)).map((t) => t.photo);
        const moved = trashed.length ? trashed : photosByIds(ids);
        if (moved.length) setPhotos((cur) => prependMissing(moved, cur));
        setTrash((prev) => prev.filter((t) => !set.has(t.photo.id)));
        invalidateLocalSortIndex();
        invalidateLocalPeopleIndex();
        invalidateLocalAlbumsIndex();
        adjustPeopleCountsForPhotos(moved, 1);
        applyPhotoRestoreCount(moved.length);
        const pendingDeletes = ids.map((id) => pendingDeletesRef.current.get(id)).filter(Boolean);
        const done = pendingToast(`Restoring ${plural(ids.length, 'item')}…`);
        // Send the photos the server did not restore back to the trash, where the optimistic restore took them from.
        const rollBack = (failedIds: string[]) => {
            const failedSet = new Set(failedIds);
            const failedPhotos = moved.filter((p) => failedSet.has(p.id));
            setPhotos((cur) => cur.filter((p) => !failedSet.has(p.id)));
            adjustPeopleCountsForPhotos(failedPhotos, -1);
            applyPhotoDeleteCount(failedPhotos.length);
            removeLocalSortIndexRows(failedIds);
            setTrash((prev) => [...failedPhotos.map((photo) => ({ photo, purgesInDays: 30 })), ...prev]);
        };
        void Promise.allSettled(pendingDeletes)
            .then(() => post<{ jobId?: string; status?: string }>('/photos/trash/restore', { filenames: ids }))
            .then((response) => {
                done();
                if (response?.status === 'queued' && response.jobId) {
                    // The server restores these in the background. The Activity card shows it until it ends.
                    trackJob(response.jobId, {
                        label: `Restoring ${plural(ids.length, 'item')}…`,
                        onSettled: (view) => {
                            const failedCount = view.failedItems ?? 0;
                            if (view.status === 'failed') {
                                rollBack(moved.map((p) => p.id));
                                toast(`Couldn’t restore ${plural(ids.length, 'item')}`, undefined, undefined, 'error');
                                return;
                            }
                            if (failedCount) {
                                void (view.hasFailedList ? fetchFailedItems(view.jobId) : Promise.resolve([])).then((failedIds) => {
                                    if (failedIds.length) rollBack(failedIds);
                                });
                                toast(`Restored ${Math.max(0, ids.length - failedCount)} of ${plural(ids.length, 'item')}; ${failedCount} couldn’t be restored`, undefined, undefined, 'error');
                            } else {
                                toast(`Restored ${plural(ids.length, 'item')}`);
                            }
                            publishLibraryChange('photos-restored', ['photos', 'people', 'albums', 'explore', 'trash'], { itemCount: ids.length - failedCount });
                        },
                    });
                    return;
                }
                toast(`Restored ${plural(ids.length, 'item')}`);
                publishLibraryChange('photos-restored', ['photos', 'people', 'albums', 'explore', 'trash'], { itemCount: ids.length, entityIds: ids });
            })
            .catch((error: unknown) => {
                done();
                rollBack(moved.map((p) => p.id));
                toast(failureReason(error, `Couldn’t restore ${plural(ids.length, 'item')}`), undefined, undefined, 'error');
            });
    }, [adjustPeopleCountsForPhotos, photosByIds, toast, pendingToast, applyPhotoDeleteCount, applyPhotoRestoreCount]);

    const deletePhotos = useCallback(
        (ids: string[]) => {
            if (!ids.length) return;
            const doomed = photosByIds(ids);
            setTrash((prev) => [...doomed.map((photo) => ({ photo, purgesInDays: 30 })), ...prev]);
            removeLocalSortIndexRows(ids);
            invalidateLocalPeopleIndex();
            invalidateLocalAlbumsIndex();
            adjustPeopleCountsForPhotos(doomed, -1);
            removeFromEverywhere(ids);
            applyPhotoDeleteCount(ids.length);
            // Acting on a selection ends select mode, not just the picks.
            clearSelection();
            // Put photos the server did not delete back where the optimistic removal took them from.
            const rollBack = (failedIds: string[]) => {
                const set = new Set(failedIds);
                const failedPhotos = doomed.filter((photo) => set.has(photo.id));
                setTrash((prev) => prev.filter((t) => !set.has(t.photo.id)));
                setPhotos((cur) => prependMissing(failedPhotos, cur));
                clearLocalSortIndexRemovals(failedIds);
                invalidateLocalSortIndex();
                adjustPeopleCountsForPhotos(failedPhotos, 1);
                applyPhotoRestoreCount(failedIds.length);
            };
            const done = pendingToast(`Deleting ${plural(ids.length, 'item')}…`);
            const request = post<{ jobId?: string; status?: string; deleted?: string[]; errors?: string[] }>('/photos/delete', { filenames: ids });
            const settled = request.then(() => undefined, () => undefined);
            ids.forEach((id) => pendingDeletesRef.current.set(id, settled));
            void settled.then(() => ids.forEach((id) => {
                if (pendingDeletesRef.current.get(id) === settled) pendingDeletesRef.current.delete(id);
            }));
            void request.then((response) => {
                done();
                if (response?.status === 'queued' && response.jobId) {
                    // The server finishes this in the background. The Activity card shows it until it ends.
                    trackJob(response.jobId, {
                        label: `Deleting ${plural(ids.length, 'item')}…`,
                        onSettled: (view) => {
                            const failedCount = view.failedItems ?? 0;
                            if (view.status === 'failed') {
                                rollBack(ids);
                                toast(`Couldn’t delete ${plural(ids.length, 'item')}`, undefined, undefined, 'error');
                                return;
                            }
                            const succeeded = Math.max(0, ids.length - failedCount);
                            if (failedCount) {
                                // Put back only the photos the server named. Without a list, read the gallery again.
                                void (view.hasFailedList ? fetchFailedItems(view.jobId) : Promise.resolve([])).then((failedIds) => {
                                    if (failedIds.length) rollBack(failedIds); else reloadPhotos();
                                });
                                toast(`Deleted ${succeeded} of ${plural(ids.length, 'item')}; ${failedCount} couldn’t be deleted`, undefined, undefined, 'error');
                            } else {
                                toast(`Deleted ${plural(ids.length, 'item')}`);
                            }
                            publishLibraryChange('photos-deleted', ['photos', 'people', 'albums', 'explore', 'trash'], { itemCount: succeeded });
                        },
                    });
                    return;
                }
                if (response?.status === 'queued') {
                    toast(`Moving ${plural(ids.length, 'item')} to Recently Deleted`);
                    return;
                }
                // The server reports per-photo failures in a 200 response; a photo it could not trash would
                // otherwise look deleted until the next reload brought it back.
                const failedIds = Array.isArray(response?.deleted) ? failedDeleteIds(ids, response.errors) : [];
                const succeededIds = failedIds.length ? ids.filter((id) => !failedIds.includes(id)) : ids;
                if (failedIds.length) rollBack(failedIds);
                if (failedIds.length === ids.length) {
                    toast(`Couldn’t delete ${plural(ids.length, 'item')}`, undefined, undefined, 'error');
                    return;
                }
                // No Undo on the toast: deleted photos are restored from Recently Deleted.
                toast(
                    failedIds.length
                        ? `Deleted ${succeededIds.length} of ${plural(ids.length, 'item')}; ${failedIds.length} couldn’t be deleted`
                        : `Deleted ${plural(ids.length, 'item')}`,
                    undefined,
                    undefined,
                    failedIds.length ? 'error' : undefined,
                );
                publishLibraryChange('photos-deleted', ['photos', 'people', 'albums', 'explore', 'trash'], {
                    itemCount: succeededIds.length, entityIds: succeededIds,
                });
            }).catch((error: unknown) => {
                done();
                // Roll back the optimistic removal on failure.
                rollBack(ids);
                toast(failureReason(error, `Couldn’t delete ${plural(ids.length, 'item')}`), undefined, undefined, 'error');
            });
        },
        [photosByIds, adjustPeopleCountsForPhotos, removeFromEverywhere, toast, pendingToast, clearSelection, applyPhotoDeleteCount, applyPhotoRestoreCount, reloadPhotos],
    );

    const reloadTrash = useCallback(async () => {
        setTrashLoading(true);
        try {
            const now = Date.now();
            // Page through the whole trash (200 per request) so nothing past the first page is hidden.
            const items: TrashItem[] = [];
            for (;;) {
                const res = await get<{ photos?: (BackendPhoto & { purgeAt?: string })[]; total?: number }>(`/photos/trash?limit=200&offset=${items.length}`);
                const page = Array.isArray(res?.photos) ? res.photos : [];
                items.push(...page.map((p) => {
                    const purgeAt = (p as { purgeAt?: string }).purgeAt;
                    const days = purgeAt ? Math.max(0, Math.ceil((new Date(purgeAt).getTime() - now) / 86400000)) : 30;
                    return { photo: mapPhoto(p), purgesInDays: days };
                }));
                setTrash(items.slice());
                if (page.length < 200 || (typeof res?.total === 'number' && items.length >= res.total)) break;
            }
        } catch {
            // keep the current list on failure
        } finally {
            setTrashLoading(false);
        }
    }, []);

    const restoreAllTrash = useCallback(() => {
        const snapshot = trash;
        setTrash([]);
        const moved = snapshot.map((t) => t.photo);
        const movedIds = moved.map((p) => p.id);
        // Un-hide the rows a delete hid locally; without this a restored photo
        // stays missing from the gallery on this browser until the marker is
        // cleared, even though the server has it again.
        clearLocalSortIndexRemovals(movedIds);
        setPhotos((cur) => [...moved, ...cur]);
        invalidateLocalSortIndex();
        invalidateLocalPeopleIndex();
        invalidateLocalAlbumsIndex();
        adjustPeopleCountsForPhotos(moved, 1);
        applyPhotoRestoreCount(moved.length);
        const done = pendingToast('Restoring everything from Recently Deleted…');
        void post<{ restored?: string[]; jobId?: string; status?: string }>('/photos/trash/restore-all', {})
            .then((res) => {
                done();
                if (res?.status === 'queued' && res.jobId) {
                    // The server restores these in the background. The Activity card shows it until it ends.
                    trackJob(res.jobId, {
                        label: 'Restoring everything from Recently Deleted…',
                        onSettled: (view) => {
                            if (view.status === 'done') {
                                toast('Restored everything from Recently Deleted');
                                publishLibraryChange('photos-restored', ['photos', 'people', 'albums', 'explore', 'trash'], { itemCount: moved.length });
                                return;
                            }
                            // Some photos stayed in the trash. Read both lists again so the screen matches the server.
                            void reloadTrash();
                            reloadPhotos();
                            toast(view.status === 'failed' ? 'Couldn’t restore everything' : `${view.failedItems ?? 0} photos couldn’t be restored`, undefined, undefined, 'error');
                        },
                    });
                    return;
                }
                // The server's list also covers photos this tab never had in its trash cache.
                const restored = (res?.restored ?? []).filter((name) => !movedIds.includes(name));
                if (restored.length) {
                    clearLocalSortIndexRemovals(restored);
                    invalidateLocalSortIndex();
                }
                toast('Restored everything from Recently Deleted');
            })
            .catch(() => {
                done();
                setTrash(snapshot);
                adjustPeopleCountsForPhotos(moved, -1);
                applyPhotoDeleteCount(moved.length);
                removeLocalSortIndexRows(movedIds);
                toast('Couldn’t restore everything', undefined, undefined, 'error');
            });
    }, [adjustPeopleCountsForPhotos, trash, toast, pendingToast, applyPhotoDeleteCount, applyPhotoRestoreCount, reloadTrash, reloadPhotos]);

    const purgePhoto = useCallback((id: string) => {
        const snapshot = trash;
        setTrash((prev) => prev.filter((t) => t.photo.id !== id));
        const done = pendingToast('Deleting photo…');
        void post('/photos/trash/purge', { filenames: [id] }).then(() => {
            done();
            toast('Photo deleted');
        }).catch(() => {
            done();
            setTrash(snapshot);
            toast('Couldn’t delete photo', undefined, undefined, 'error');
        });
    }, [trash, toast, pendingToast]);

    const purgeAllTrash = useCallback(() => {
        const snapshot = trash;
        if (!snapshot.length) return;
        setTrash([]);
        const done = pendingToast('Emptying Recently Deleted…');
        // The server empties everything in the trash, including photos this tab has not loaded.
        void post('/photos/trash/purge-all', {})
            .then(() => { done(); toast('Recently Deleted emptied'); })
            .catch(() => {
                done();
                setTrash(snapshot);
                toast('Couldn’t empty Recently Deleted', undefined, undefined, 'error');
            });
    }, [trash, toast, pendingToast]);

    const reloadAlbumTrash = useCallback(async () => {
        setAlbumTrashLoading(true);
        try {
            const res = await get<{ albums?: Album[] }>('/albums/trash');
            const now = Date.now();
            const items: AlbumTrashItem[] = Array.isArray(res?.albums)
                ? res.albums.map((album) => {
                    const days = album.purgeAt ? Math.max(0, Math.ceil((new Date(album.purgeAt).getTime() - now) / 86400000)) : 30;
                    return { album, purgesInDays: days };
                })
                : [];
            setAlbumTrash(items);
        } catch {
            // keep the current list on failure
        } finally {
            setAlbumTrashLoading(false);
        }
    }, []);

    const restoreAlbum = useCallback((id: string) => {
        const snapshot = albumTrash;
        const restored = snapshot.find((t) => t.album.id === id);
        setAlbumTrash((prev) => prev.filter((t) => t.album.id !== id));
        if (restored) setAlbums((prev) => [restored.album, ...prev]);
        // The active-albums overlay hides any id with a delete tombstone
        // regardless of what the index says, so a restored album must clear
        // its tombstone or it stays invisible until the (7-day) TTL expires.
        clearAlbumDeleteTombstone(id);
        invalidateLocalAlbumsIndex();
        const done = pendingToast('Restoring album…');
        void post(`/albums/${encodeURIComponent(id)}/restore`, {}).then(() => {
            done();
            toast('Album restored');
        }).catch((error: unknown) => {
            done();
            setAlbumTrash(snapshot);
            if (restored) setAlbums((prev) => prev.filter((a) => a.id !== id));
            beginAlbumDelete(id); // still soft-deleted server-side; keep hiding it
            toast(failureReason(error, `Couldn’t restore ${albumTitle(restored?.album.name)}`), undefined, undefined, 'error');
        });
    }, [albumTrash, toast, pendingToast]);

    const purgeAlbum = useCallback((id: string) => {
        const snapshot = albumTrash;
        setAlbumTrash((prev) => prev.filter((t) => t.album.id !== id));
        // Unconditionally establish a tombstone, not just preserve one that
        // might already exist: the preceding soft delete can have happened
        // in another browser/device, or before this browser's local storage
        // was cleared, so there is no guarantee one is already present (see
        // docs/audits/album-persistence-recheck-2026-10-22.md finding #2).
        // Deliberately never cleared, before or after the request: a
        // permanent backend delete does not retroactively remove this id
        // from an already-downloaded stale index snapshot, so the active-
        // albums overlay must keep hiding it regardless of outcome -- the
        // tombstone is left to expire via its own TTL instead.
        beginAlbumDelete(id);
        invalidateLocalAlbumsIndex();
        const done = pendingToast('Deleting album…');
        void post(`/albums/${encodeURIComponent(id)}/purge`, {}).then(() => {
            done();
            toast('Album deleted');
        }).catch((error: unknown) => {
            done();
            setAlbumTrash(snapshot);
            toast(failureReason(error, `Couldn’t permanently delete ${albumTitle(snapshot.find((t) => t.album.id === id)?.album.name)}`), undefined, undefined, 'error');
        });
    }, [albumTrash, toast, pendingToast]);

    // No longer fetched unconditionally on app mount -- AlbumsPage's own
    // mount effect enqueues this (queue-managed, canceled on tab-leave) only
    // when the user actually visits Albums. See the 2026-10-01 boot-request
    // audit: this was one of six independent fetches StoreProvider fired in
    // parallel in the same mount tick regardless of which tab was open.

    const fetchExplore = useCallback(async () => {
        setExploreLoading(true);
        try {
            const data = await get<{ places?: ExploreGroup[]; things?: ExploreGroup[] }>('/explore');
            setPlacesState(Array.isArray(data?.places) ? data.places.map(mapPlace) : []);
            setThingsState(Array.isArray(data?.things) ? data.things.map(mapThing) : []);
        } catch {
            // leave whatever we have on transient failures
        } finally {
            setExploreLoading(false);
        }
    }, []);

    // No longer fetched unconditionally on app mount -- see the fetchAlbums
    // comment above; ExplorePage's own mount effect enqueues this instead.

    const reloadExplore = useCallback(() => { void fetchExplore(); }, [fetchExplore]);

    // Album contents are served by the backend a screenful at a time and more are fetched only as the
    // user scrolls (a 50,000-photo album is never pulled in one go).
    const ALBUM_PAGE = 120;
    const albumLoadSeq = useRef<Record<string, number>>({});
    const albumOffsets = useRef<Record<string, number>>({});
    const albumLoadingMore = useRef<Record<string, boolean>>({});
    const [albumPaging, setAlbumPaging] = useState<Record<string, { total: number; hasMore: boolean }>>({});
    const fetchAlbumPage = useCallback(async (id: string, offset: number) => {
        const res = await get<{ album?: Album; photos?: BackendPhoto[]; hasMore?: boolean; total?: number }>(
            `/albums/${encodeURIComponent(id)}?offset=${offset}&limit=${ALBUM_PAGE}${getCachedMediaToken() ? '&directMedia=1' : ''}`,
        );
        const page = Array.isArray(res?.photos) ? res.photos.map((p) => mapPhoto(p)) : [];
        albumOffsets.current[id] = offset + page.length;
        setAlbumPaging((prev) => ({ ...prev, [id]: { total: res?.total ?? page.length, hasMore: Boolean(res?.hasMore) && page.length > 0 } }));
        return { page, album: res?.album };
    }, []);
    const openAlbum = useCallback(async (id: string) => {
        const scope = pendingEditScope();
        const deleted = () => hasAlbumDeleteTombstone(id, scope);
        // A tombstoned id is still "not found" from the user's perspective --
        // bailing without touching any of the three status flags would leave
        // AlbumsPage's albumResolving permanently true (its effect only
        // re-fires when albumResolving/explicitAlbumId change, neither of
        // which this id's resolution would ever flip), stranding the user on
        // the "Opening album…" spinner with no retry/back route.
        const markGone = () => setAlbumNotFoundIds((prev) => (prev[id] ? prev : { ...prev, [id]: true }));
        if (deleted()) { markGone(); return; }
        const seq = (albumLoadSeq.current[id] ?? 0) + 1;
        albumLoadSeq.current[id] = seq;
        const createTokens = albumCreateReadTokens(scope);
        const stale = () => albumLoadSeq.current[id] !== seq || scope !== pendingEditScope();
        setAlbumPhotosLoadingIds((prev) => ({ ...prev, [id]: true }));
        setAlbumNotFoundIds((prev) => (prev[id] ? { ...prev, [id]: false } : prev));
        setAlbumOpenFailedIds((prev) => (prev[id] ? { ...prev, [id]: false } : prev));
        setAlbumOpenTerminalIds((prev) => (prev[id] ? { ...prev, [id]: false } : prev));
        try {
            const { page, album } = await fetchAlbumPage(id, 0);
            if (stale()) return;
            if (deleted()) { markGone(); return; }
            setAlbumPhotos((prev) => ({ ...prev, [id]: page }));
            if (album) {
                // .map alone silently drops this fetch when `id` isn't already
                // loaded (e.g. a deep link opened before the albums list ever
                // loaded, or one the index hasn't caught up on yet) -- insert
                // it instead of discarding the direct-by-id fetch we just paid
                // for. See AlbumsPage's selectedId resolution, which relies on
                // this to resolve an unloaded album rather than substituting
                // an arbitrary other one.
                setAlbums((prev) => {
                    // The updater can run after a delete even when the GET
                    // resolved first; recheck deletion at state-application time.
                    if (stale() || deleted()) return prev;
                    return prev.some((a) => a.id === id)
                        ? prev.map((a) => (a.id === id ? applyPendingEdits('album', id, { ...a, ...album }) : a))
                        : [...prev, applyPendingEdits('album', id, album)];
                });
                // Keep a pending creation receipt's draft in sync with this
                // confirmed server state -- otherwise, if a stale index miss
                // later forces the overlay to reconstruct the row from the
                // receipt alone, it would regress back to the empty-at-
                // creation draft (e.g. photoCount 0) despite a successful
                // save (see docs/audits/album-persistence-2026-10-22.md
                // finding #5).
                observeAlbumSourceRows([album], createTokens, scope);
            }
        } catch (error) {
            if (stale()) return;
            if (deleted()) { markGone(); return; }
            setAlbumPhotos((prev) => ({ ...prev, [id]: prev[id] ?? [] }));
            // Only a confirmed 404 means "this album doesn't exist" -- a
            // network/5xx failure must stay resolvable-by-retry, not flip to
            // a dead-end not-found state.
            const status = (error as { status?: number })?.status;
            if (status === 404) {
                setAlbumNotFoundIds((prev) => ({ ...prev, [id]: true }));
                // A direct by-id read returning 404 is as authoritative as
                // existence checks get -- someone else may have deleted or
                // purged this album. Treat it exactly like a confirmed
                // delete: tombstone it so a stale cached index can't
                // resurrect it, and drop it from the in-memory list (which
                // may still hold it from this session's own optimistic
                // createAlbum) instead of leaving a ghost row that only
                // isAlbumMissing flags but nothing actually removes (see
                // docs/audits/album-persistence-recheck2-2026-10-22.md
                // finding #2).
                beginAlbumDelete(id);
                setAlbums((prev) => prev.filter((a) => a.id !== id));
            } else if (status && status >= 400 && status < 500 && status !== 408 && status !== 429) {
                // Rejected requests need a terminal UI, but are not evidence
                // that the album was deleted and must not create tombstones.
                setAlbumOpenTerminalIds((prev) => ({ ...prev, [id]: true }));
            } else {
                setAlbumOpenFailedIds((prev) => ({ ...prev, [id]: true }));
            }
        } finally {
            if (!stale()) setAlbumPhotosLoadingIds((prev) => ({ ...prev, [id]: false }));
        }
    }, [fetchAlbumPage]);
    const isAlbumMissing = useCallback((id: string) => Boolean(albumNotFoundIds[id]), [albumNotFoundIds]);
    const isAlbumOpenTerminal = useCallback((id: string) => Boolean(albumOpenTerminalIds[id]), [albumOpenTerminalIds]);
    const isAlbumOpenFailed = useCallback((id: string) => Boolean(albumOpenFailedIds[id]), [albumOpenFailedIds]);
    const loadMoreAlbumPhotos = useCallback((id: string) => {
        if (albumLoadingMore.current[id] || !albumPaging[id]?.hasMore) return;
        albumLoadingMore.current[id] = true;
        const seq = albumLoadSeq.current[id];
        void fetchAlbumPage(id, albumOffsets.current[id] ?? 0)
            .then(({ page }) => {
                if (albumLoadSeq.current[id] !== seq) return;
                setAlbumPhotos((prev) => {
                    const have = prev[id] ?? [];
                    const seen = new Set(have.map((p) => p.id));
                    return { ...prev, [id]: [...have, ...page.filter((p) => !seen.has(p.id))] };
                });
            })
            .catch(() => setAlbumPaging((prev) => ({ ...prev, [id]: { total: prev[id]?.total ?? 0, hasMore: false } })))
            .finally(() => { albumLoadingMore.current[id] = false; });
    }, [fetchAlbumPage, albumPaging]);
    const albumPhotosTotal = useCallback((id: string) => albumPaging[id]?.total, [albumPaging]);
    const albumPhotosHasMore = useCallback((id: string) => Boolean(albumPaging[id]?.hasMore), [albumPaging]);

    const albumPhotosById = useCallback((id: string) => applyPendingPhotoCollection(albumPhotos[id]), [albumPhotos]);
    const isAlbumPhotosLoading = useCallback((id: string) => Boolean(albumPhotosLoadingIds[id]), [albumPhotosLoadingIds]);

    const createAlbum = useCallback(
        async (name?: string): Promise<string> => {
            const finalName = (name ?? 'New album').trim() || 'New album';
            const done = pendingToast('Creating album…');
            try {
                const res = await post<{ album?: Album }>('/albums', { name: finalName });
                done();
                const created = res?.album;
                if (created) {
                    // Persist a creation receipt *before* invalidating the index
                    // cache: a loadAlbums() triggered by the invalidation (or by
                    // navigating straight to this album, or by another tab) can
                    // otherwise read a snapshot that predates this write and
                    // silently drop the new album (see
                    // docs/audits/birthday-album-incident-2026-10-22.md). The
                    // receipt retains its latest confirmed draft even if an older
                    // index is read after a newer source response.
                    beginAlbumCreate(created.id, { name: created.name, photoCount: created.photoCount, coverThumbnailUrl: created.coverThumbnailUrl, updatedAt: created.updatedAt });
                    setAlbums((prev) => [...prev, created]);
                    invalidateLocalAlbumsIndex();
                    publishLibraryChange('album-created', ['albums'], { itemCount: 1 });
                    return created.id;
                }
            } catch {
                done();
                toast('Couldn’t create album', undefined, undefined, 'error');
            }
            return '';
        },
        [toast, pendingToast],
    );

    // Smart albums: server picks the matching photos by `rule` (location,
    // recent-upload, person, event-window, tag-object -- see SMART_ALBUM_RULES
    // in AlbumsPage.tsx) and creates/returns the album in one call.
    const autoCreateAlbum = useCallback(
        async (rule: string): Promise<{ albumId: string; count: number; message?: string }> => {
            const done = pendingToast('Creating smart album…');
            try {
                const res = await post<{ album?: Album; count?: number; photoCount?: number; message?: string; status?: string; jobId?: string }>('/albums/autocreate', { rule });
                done();
                if (res?.status === 'queued' && res.jobId) {
                    // The worker scans the library. The Activity card shows the job; this call ends when the job does.
                    const jobId = res.jobId;
                    return await new Promise<{ albumId: string; count: number; message?: string }>((resolve) => {
                        trackJob(jobId, {
                            label: 'Creating a smart album…',
                            onSettled: (view) => {
                                if (view.status !== 'done') {
                                    toast('Couldn’t create smart album', undefined, undefined, 'error');
                                    resolve({ albumId: '', count: 0 });
                                    return;
                                }
                                if (!view.albumId) {
                                    resolve({ albumId: '', count: 0, message: view.message });
                                    return;
                                }
                                invalidateLocalAlbumsIndex();
                                void fetchAlbums(true).then(() => {
                                    publishLibraryChange('album-created', ['albums'], { itemCount: 1 });
                                    resolve({ albumId: view.albumId as string, count: Math.max(1, view.totalItems ?? 1) });
                                });
                            },
                        });
                    });
                }
                const created = res?.album;
                // `count` is albums created; the toast wants the album's photos.
                const count = Number(res?.photoCount ?? created?.photoCount ?? res?.count ?? 0);
                if (count > 0 && created) {
                    setAlbums((prev) => (prev.some((a) => a.id === created.id) ? prev : [created, ...prev]));
                    invalidateLocalAlbumsIndex();
                    publishLibraryChange('album-created', ['albums'], { itemCount: 1 });
                    return { albumId: created.id, count };
                }
                return { albumId: '', count: 0, message: res?.message };
            } catch {
                done();
                toast('Couldn’t create smart album', undefined, undefined, 'error');
                return { albumId: '', count: 0 };
            }
        },
        [toast, pendingToast, fetchAlbums],
    );

    // Tracks the rename transaction chain per album, same shape/reasoning as
    // rotationEditsRef/personNameEditsRef above.
    type AlbumNameEdit = { name: string; failed?: boolean; scope: string; previous?: AlbumNameEdit; baseline: string };
    const albumNameEditsRef = useRef(new Map<string, AlbumNameEdit>());

    const renameAlbum = useCallback((id: string, name: string) => {
        const trimmed = name.trim();
        if (!trimmed) return;
        const scope = pendingEditScope();
        // A stale cross-tab/cross-device view can still show an album
        // another session already deleted (nothing proactively prunes
        // `albums` state on a tombstone sync; that only happens on the next
        // loadAlbums() pass) -- don't let a rename appear to succeed against it.
        if (hasAlbumDeleteTombstone(id, scope)) return;
        // Same transaction chain as rotationEditsRef/personNameEditsRef:
        // `previous`/`failed` let an overlapping failure walk back past other
        // failed attempts instead of unconditionally reinstalling whichever
        // name this particular edit happened to capture (which, for the
        // second of two overlapping renames, is the first rename's still-
        // unsaved optimistic name, not the real baseline); `baseline` carries
        // the true pre-chain name through every edit so falling off the end
        // of the chain restores it instead of that optimistic value.
        const previousEdit = albumNameEditsRef.current.get(id);
        const baseline = previousEdit ? previousEdit.baseline : albums.find((a) => a.id === id)?.name ?? trimmed;
        const albumEdit: AlbumNameEdit = { name: trimmed, scope, previous: previousEdit, baseline };
        albumNameEditsRef.current.set(id, albumEdit);
        const edit = beginPendingEdit('album', id, { name: trimmed });
        setAlbums((prev) => prev.map((a) => (a.id === id ? { ...a, name: trimmed } : a)));
        invalidateLocalAlbumsIndex();
        const done = pendingToast('Renaming album…');
        void savePendingEdits([edit], () => post(`/albums/${encodeURIComponent(id)}/rename`, { name: trimmed })).then(() => {
            done();
            confirmPendingEdit(edit);
            albumEdit.previous = undefined;
            if (edit.scope !== pendingEditScope()) return;
            requestJobPoll();
            publishLibraryChange('album-renamed', ['albums'], { itemCount: 1 });
        }).catch((renameError: unknown) => {
            done();
            rollbackPendingEdit(edit);
            // Mark failed even if superseded, so a later overlapping rename's
            // own failure handler knows to skip over this one when walking back.
            albumEdit.failed = true;
            if (edit.scope !== pendingEditScope() || albumNameEditsRef.current.get(id) !== albumEdit) return;
            let restore = albumEdit.previous;
            while (restore?.failed) restore = restore.previous;
            const restoredName = restore ? restore.name : albumEdit.baseline;
            if (restore) albumNameEditsRef.current.set(id, restore);
            else albumNameEditsRef.current.delete(id);
            // Route through the journal overlay rather than setting
            // `restoredName` directly: reconciliation may have since learned
            // a newer authoritative name for this album (e.g. another
            // client's rename, confirmed via acceptSourceEdits) while this
            // rename was in flight. applyPendingEdits keeps that authoritative
            // value if the journal still has one, falling back to
            // restoredName only when it doesn't -- without this, the sidebar
            // (set directly here) could regress behind the detail view
            // (which already reads through this same overlay).
            setAlbums((prev) => prev.map((a) => (a.id === id ? applyPendingEdits('album', a.id, { ...a, name: restoredName }) : a)));
            toast(failureReason(renameError, `Couldn’t rename ${albumTitle(albumEdit.baseline)}`), undefined, undefined, 'error');
        });
    }, [albums, toast]);

    const addPhotosToAlbum = useCallback(
        (albumId: string, ids: string[]): Promise<void> => {
            const scope = pendingEditScope();
            const deleted = () => hasAlbumDeleteTombstone(albumId, scope);
            if (!ids.length || deleted()) return Promise.resolve();
            const album = albums.find((a) => a.id === albumId);
            const idSet = new Set(ids);
            const added = photosByIds(ids);
            setAlbums((prev) => prev.map((a) => (a.id === albumId ? { ...a, photoCount: a.photoCount + ids.length } : a)));
            // Optimistically drop the added photos into the album's photo cache
            // so opening the album shows them *immediately* -- otherwise a brand
            // new album (or one whose fetch is slow) appears empty for as long
            // as the server round-trip takes, which read as "nothing happened"
            // for minutes. The server fetch below reconciles order/cover.
            if (added.length) {
                setAlbumPhotos((prev) => {
                    const existing = prev[albumId] ?? [];
                    const rest = existing.filter((p) => !idSet.has(p.id));
                    return { ...prev, [albumId]: [...added, ...rest] };
                });
            }
            invalidateLocalAlbumsIndex();
            const done = pendingToast(`Adding ${ids.length} to “${albumDisplayName(album?.name) || 'album'}”…`);
            // Returned so a caller adding several chunks can await each one: the server
            // read-modify-writes the album row, so concurrent adds overwrite each other.
            const undoOptimistic = (count: number, drop: Set<string>) => {
                setAlbums((prev) => prev.map((a) => (a.id === albumId ? { ...a, photoCount: Math.max(0, a.photoCount - count) } : a)));
                setAlbumPhotos((prev) => (prev[albumId]
                    ? { ...prev, [albumId]: prev[albumId].filter((p) => !drop.has(p.id)) }
                    : prev));
            };
            return post<{ success?: boolean; added?: string[]; errors?: string[]; album?: Album; status?: string; jobId?: string }>(
                `/albums/${encodeURIComponent(albumId)}/photos/add`, { filenames: ids },
            )
                .then((res) => {
                    done();
                    if (scope !== pendingEditScope()) return;
                    if (res?.status === 'queued' && res.jobId) {
                        // The server adds these in the background. The Activity card shows the job; this call ends when the job does.
                        const jobId = res.jobId;
                        const albumName = albumDisplayName(album?.name) || 'album';
                        return new Promise<void>((resolve) => {
                            trackJob(jobId, {
                                label: `Adding ${ids.length} to “${albumName}”…`,
                                onSettled: (view) => {
                                    resolve();
                                    if (scope !== pendingEditScope() || deleted()) return;
                                    const failedCount = view.failedItems ?? 0;
                                    if (view.status === 'failed') {
                                        undoOptimistic(ids.length, idSet);
                                        toast(`Couldn’t add ${plural(ids.length, 'photo')} to ${albumTitle(albumName)}`, undefined, undefined, 'error');
                                        return;
                                    }
                                    if (failedCount) {
                                        // The server does not keep which photos failed for an add; read the album again.
                                        undoOptimistic(failedCount, new Set());
                                        toast(`Added ${Math.max(0, ids.length - failedCount)} of ${ids.length} to “${albumName}”; ${failedCount} couldn’t be added`, undefined, undefined, 'error');
                                    } else {
                                        toast(`Added ${ids.length} to “${albumName}”`);
                                    }
                                    publishLibraryChange('album-photos-added', ['albums'], { itemCount: ids.length - failedCount });
                                    void openAlbum(albumId);
                                },
                            });
                        });
                    }
                    // Update the creation receipt straight from this response,
                    // not just from the follow-up detail refresh below: the
                    // membership is already confirmed saved at this point, so
                    // a failed/slow detail GET must not be able to make the
                    // persisted draft regress back to its empty-at-creation
                    // count if a stale index later forces a reconstruction
                    // from the receipt (see
                    // docs/audits/album-persistence-recheck-2026-10-22.md
                    // finding #4).
                    if (res?.album) {
                        updateAlbumCreateReceipt(albumId, { name: res.album.name, photoCount: res.album.photoCount, coverThumbnailUrl: res.album.coverThumbnailUrl, updatedAt: res.album.updatedAt });
                    }
                    if (deleted()) return;
                    publishLibraryChange('album-photos-added', ['albums'], { itemCount: ids.length });
                    toast(`Added ${ids.length} to “${albumDisplayName(res?.album?.name ?? album?.name) || 'album'}”`);
                    // Reconcile with the server (cover, ordering). The cache is
                    // already seeded above, so this refresh never shows a spinner.
                    void openAlbum(albumId);
                })
                .catch((error: unknown) => {
                    done();
                    if (scope !== pendingEditScope() || deleted()) return;
                    setAlbums((prev) => prev.map((a) => (a.id === albumId ? { ...a, photoCount: Math.max(0, a.photoCount - ids.length) } : a)));
                    setAlbumPhotos((prev) => (prev[albumId]
                        ? { ...prev, [albumId]: prev[albumId].filter((p) => !idSet.has(p.id)) }
                        : prev));
                    toast(failureReason(error, `Couldn’t add ${plural(ids.length, 'photo')} to ${albumTitle(album?.name)}`), undefined, undefined, 'error');
                });
        },
        [albums, photosByIds, openAlbum, toast, pendingToast],
    );

    // /albums/delete-multiple deliberately returns HTTP 200 with success:false
    // and a populated albumErrors on a per-album lookup/write failure -- see
    // docs/audits/red-dress-album-incident-2026-10-22.md, where two such
    // responses were treated as full successes because nothing inspected
    // the body. deletedAlbums/albumErrors must be read on every call.
    // Takes photos out of one album only; they stay in the library (unlike deletePhotos).
    const removePhotosFromAlbum = useCallback((albumId: string, ids: string[]) => {
        if (!ids.length) return;
        const idSet = new Set(ids);
        const cached = albumPhotosRef.current[albumId];
        const gone = cached ? cached.filter((p) => idSet.has(p.id)).length : ids.length;
        setAlbumPhotos((prev) => (prev[albumId] ? { ...prev, [albumId]: prev[albumId].filter((p) => !idSet.has(p.id)) } : prev));
        setAlbums((prev) => prev.map((a) => (a.id === albumId ? { ...a, photoCount: Math.max(0, a.photoCount - gone) } : a)));
        clearSelection();
        invalidateLocalAlbumsIndex();
        const done = pendingToast(`Removing ${ids.length === 1 ? '1 item' : `${ids.length} items`} from the album…`);
        void post<{ success?: boolean; removed?: number; album?: Album }>(
            `/albums/${encodeURIComponent(albumId)}/photos/remove`, { filenames: ids },
        )
            .then(() => {
                done();
                publishLibraryChange('album-photos-removed', ['albums'], { itemCount: ids.length });
                // Say where the photos still are, and offer the way back.
                const name = albumsRef.current.find((a) => a.id === albumId)?.name;
                toast(
                    `Removed ${ids.length === 1 ? '1 item' : `${ids.length} items`} from ${name ? `“${name}”` : 'the album'}. ${ids.length === 1 ? 'It’s' : 'They’re'} still in Photos.`,
                    'Undo',
                    () => { void addPhotosToAlbum(albumId, ids); },
                );
                void openAlbum(albumId);
            })
            .catch((error: unknown) => {
                done();
                toast(failureReason(error, `Couldn’t remove ${plural(ids.length, 'photo')} from ${albumTitle(albumsRef.current.find((a) => a.id === albumId)?.name)}`), undefined, undefined, 'error');
                void openAlbum(albumId);
            });
    }, [openAlbum, toast, pendingToast, clearSelection, addPhotosToAlbum]);

    type DeleteMultipleResponse = { deletedAlbums?: string[]; albumErrors?: { albumId: string; error: string }[]; success?: boolean };

    // A snapshot belongs to a live delete attempt, not to the album ID.
    // Out-of-band restore/purge breaks the chain; a later delete must capture
    // its own current row. Snapshots need only outlive their pending requests.
    const albumDeleteBaselines = useRef(new WeakMap<AlbumDeleteTombstone, Album>());
    const deleteAlbums = useCallback((ids: string[]) => {
        if (!ids.length) return;
        const scope = pendingEditScope();
        const requested = Array.from(new Set(ids));
        const idSet = new Set(requested);
        const removed = albums.filter((a) => idSet.has(a.id));
        const removedById = new Map(removed.map(album => [album.id, album]));
        setAlbums((prev) => prev.filter((a) => !idSet.has(a.id)));
        const attempts = requested.map((id) => {
            const attempt = beginAlbumDelete(id);
            const previous = previousAlbumDeleteAttempt(attempt);
            const baseline = removedById.get(id)
                ?? (previous ? albumDeleteBaselines.current.get(previous) : undefined);
            if (baseline) albumDeleteBaselines.current.set(attempt, baseline);
            return attempt;
        });
        const rollback = (failedIds: Set<string>) => {
            const rows = attempts.flatMap(attempt => {
                if (!failedIds.has(attempt.id) || !rollbackAlbumDelete(attempt)) return [];
                const album = albumDeleteBaselines.current.get(attempt);
                return album ? [album] : [];
            });
            if (scope !== pendingEditScope()) return;
            setAlbums(prev => {
                const present = new Set(prev.map(album => album.id));
                return [...prev, ...rows.filter(album => !present.has(album.id))];
            });
        };
        invalidateLocalAlbumsIndex();
        const done = pendingToast(requested.length === 1 ? 'Deleting album…' : `Deleting ${requested.length} albums…`);
        void post<DeleteMultipleResponse>('/albums/delete-multiple', { albumIds: requested })
            .then((res) => {
                done();
                const errors = new Set((res?.albumErrors ?? []).map(error => error.albumId));
                const confirmed = new Set(res?.deletedAlbums ?? []);
                // An omitted acknowledgement is not a confirmed deletion.
                const failedIds = new Set(requested.filter(id => !confirmed.has(id) || errors.has(id)));
                rollback(failedIds);
                if (scope !== pendingEditScope()) return;
                const succeededCount = requested.length - failedIds.size;
                if (succeededCount > 0) {
                    publishLibraryChange('albums-deleted', ['albums'], { itemCount: succeededCount });
                }
                if (failedIds.size) {
                    toast(
                        succeededCount > 0
                            ? `Deleted ${succeededCount} of ${requested.length} albums — ${failedIds.size} failed`
                            : `Couldn’t delete ${failedIds.size === 1 ? albumTitle(removed.find((a) => failedIds.has(a.id))?.name) : plural(failedIds.size, 'album')}`,
                        undefined, undefined, succeededCount > 0 ? undefined : 'error',
                    );
                } else if (succeededCount === 1 && removed.length === 1) {
                    toast(`Deleted “${removed[0].name}”`);
                } else {
                    toast(`Deleted ${succeededCount} album${succeededCount === 1 ? '' : 's'}`);
                }
            })
            .catch((error: unknown) => {
                done();
                rollback(idSet);
                if (scope !== pendingEditScope()) return;
                toast(failureReason(error, requested.length === 1 ? `Couldn’t delete ${albumTitle(removed[0]?.name)}` : `Couldn’t delete ${plural(requested.length, 'album')}`), undefined, undefined, 'error');
            })
            .finally(() => { attempts.forEach(attempt => albumDeleteBaselines.current.delete(attempt)); });
    }, [albums, toast, pendingToast]);

    const deleteAlbum = useCallback((id: string) => { deleteAlbums([id]); }, [deleteAlbums]);

    const shareAlbum = useCallback(async (id: string, opts: { expiresInDays?: number; accessCode?: string; clearAccessCode?: boolean }) => {
        if (hasAlbumDeleteTombstone(id, pendingEditScope())) return false;
        const keepExpiry = opts.expiresInDays === undefined;
        const done = pendingToast('Updating share link…');
        try {
            const res = await post<{ album?: Album }>(`/albums/${encodeURIComponent(id)}/share`, {
                enabled: true,
                expiresInDays: keepExpiry
                    ? daysLeftOnLink(albums.find((a) => a.id === id)?.publicExpiresAt)
                    : opts.expiresInDays,
                keepExpiry,
                accessCode: opts.accessCode ?? '',
                // Only on request: with no code and no clear flag the server
                // keeps the album's existing code.
                clearAccessCode: opts.clearAccessCode === true,
            });
            if (res?.album) {
                setAlbums((prev) => prev.map((a) => (a.id === id ? { ...a, ...res.album } : a)));
            }
            invalidateLocalAlbumsIndex();
            done();
            return true;
        } catch (error) {
            done();
            toast(failureReason(error, `Couldn’t update the share link for ${albumTitle(albums.find((a) => a.id === id)?.name)}`), undefined, undefined, 'error');
            return false;
        }
    }, [albums, toast, pendingToast]);

    const revokeAlbum = useCallback(async (id: string) => {
        if (hasAlbumDeleteTombstone(id, pendingEditScope())) return;
        const done = pendingToast('Revoking share link…');
        try {
            const res = await post<{ album?: Album }>(`/albums/${encodeURIComponent(id)}/revoke`, {});
            setAlbums((prev) => prev.map((a) => (a.id === id
                ? { ...a, ...(res?.album ?? {}), isPublic: false, publicUrl: undefined }
                : a)));
            invalidateLocalAlbumsIndex();
            done();
        } catch (error) {
            done();
            toast(failureReason(error, `Couldn’t revoke the share link for ${albumTitle(albumsRef.current.find((a) => a.id === id)?.name)}`), undefined, undefined, 'error');
        }
    }, [toast, pendingToast]);

    // Primary path: one server page of clusters (named first), cut from the cached people index, then
    // more as the user scrolls -- the browser never downloads every cluster. If the index is not
    // available yet, show the preparing state and retry this paged route instead of falling back to
    // the legacy full-list endpoint.
    const reconcileDeletedPeople = useCallback(async (): Promise<{
        complete: boolean;
        indexed: Map<string, PeoplePageRow>;
    }> => {
        const ids = Array.from(deletedPeopleRef.current);
        const indexed = new Map<string, PeoplePageRow>();
        if (!ids.length) return { complete: true, indexed };
        try {
            // Keep URLs comfortably below proxy limits when a large selection
            // was deleted. The endpoint returns exact ids from the same index
            // snapshot used by the People page.
            for (let start = 0; start < ids.length; start += 50) {
                const chunk = ids.slice(start, start + 50);
                const encoded = encodeURIComponent(chunk.join(','));
                const res = await readPeoplePage(`/api/persons/page?ids=${encoded}&limit=${chunk.length}`);
                if (!res?.available || !Array.isArray(res.rows)) return { complete: false, indexed };
                for (const row of res.rows) indexed.set(row.personId, row);
            }
        } catch {
            return { complete: false, indexed };
        }
        // Keep successful tombstones for this StoreProvider's lifetime. Person
        // UUIDs are never reused, and page/id reads can briefly hit different
        // replicas while a new index is being published.
        return { complete: true, indexed };
    }, []);

    const fetchPeople = useCallback(async () => {
        const read = ++peopleReadSequenceRef.current;
        const fetchSequence = ++peopleFetchSequenceRef.current;
        setPeopleLoading(true);
        try {
            const res = await readPeoplePage(`/api/persons/page?offset=0&limit=${PEOPLE_PAGE}`);
            if (fetchSequence !== peopleFetchSequenceRef.current) return;
            if (!res?.available || !Array.isArray(res.rows)) {
                // The server answered "index not ready": show the preparing bar and let it retry.
                setPeopleHasMore(false);
                setPeopleUnavailable(true);
                reportIndexBuilding('people', true);
                return;
            }
            const reconciliation = await reconcileDeletedPeople();
            if (fetchSequence !== peopleFetchSequenceRef.current) return;
            const mapped = res.rows
                .filter((row) => !deletedPeopleRef.current.has(row.personId))
                .map(mapPersonRow)
                .map((person) => reconcilePersonName(person, read))
                .map(reconcilePersonFaceCount)
                .filter((person) => person.name || (person.faceCount ?? 0) > 0);
            // Offset tracks rows consumed from the server, including hidden
            // tombstones, otherwise load-more would request overlapping rows.
            peopleOffsetRef.current = res.consumedRows ?? res.rows.length;
            setPeople((prev) => {
                const present = new Set(mapped.map((person) => person.id));
                const pending = prev.filter((person) => {
                    const edit = personNameEditsRef.current.get(person.id);
                    return edit && edit.scope === pendingEditScope() && edit.observedRead === undefined && !present.has(person.id)
                        && !deletedPeopleRef.current.has(person.id) && (edit.name || (person.faceCount ?? 0) > 0);
                });
                return [...mapped, ...pending.map((person) => ({ ...person, name: personNameEditsRef.current.get(person.id)!.name }))];
            });
            if (reconciliation.complete) {
                const indexedDeleted = Array.from(reconciliation.indexed.values());
                const deletedUnnamed = indexedDeleted.filter((row) => !row.isNamed).length;
                setPeopleTotal(Math.max(0, (res.total ?? mapped.length) - indexedDeleted.length));
                setPeopleUnnamedTotal(Math.max(0, (res.unnamedCount ?? 0) - deletedUnnamed));
            }
            setPeopleHasMore(Boolean(res.hasMore));
            setPeopleUnavailable(false);
            reportIndexBuilding('people', false);
        } catch {
            if (fetchSequence !== peopleFetchSequenceRef.current) return;
            // Never fall back to fetching every cluster at once: show a "preparing" state and let the
            // user (or the next visit) retry the paged request.
            // A failed request (404/5xx/network) is not "building": don't claim the library is being prepared.
            console.warn('people page request failed');
            setPeopleHasMore(false);
            setPeopleUnavailable(true);
            reportIndexBuilding('people', false);
        } finally {
            if (fetchSequence === peopleFetchSequenceRef.current) setPeopleLoading(false);
        }
    }, [reconcileDeletedPeople, reconcilePersonFaceCount, reconcilePersonName]);

    const loadMorePeople = useCallback(() => {
        if (peopleLoadingMoreRef.current) return;
        const read = ++peopleReadSequenceRef.current;
        const fetchSequence = peopleFetchSequenceRef.current;
        peopleLoadingMoreRef.current = true;
        void readPeoplePage(`/api/persons/page?offset=${peopleOffsetRef.current}&limit=${PEOPLE_PAGE}`)
            .then((res) => {
                if (fetchSequence !== peopleFetchSequenceRef.current) return;
                const rawRows = Array.isArray(res?.rows) ? res.rows : [];
                const rows = rawRows
                    .filter((row) => !deletedPeopleRef.current.has(row.personId))
                    .map(mapPersonRow)
                    .map((person) => reconcilePersonName(person, read))
                    .map(reconcilePersonFaceCount)
                    .filter((person) => person.name || (person.faceCount ?? 0) > 0);
                peopleOffsetRef.current += rawRows.length;
                setPeople((prev) => {
                    const seen = new Set(prev.map((p) => p.id));
                    return [...prev, ...rows.filter((p) => !seen.has(p.id))];
                });
                setPeopleHasMore(Boolean(res?.hasMore) && rawRows.length > 0);
            })
            .catch(() => setPeopleHasMore(false))
            .finally(() => { peopleLoadingMoreRef.current = false; });
    }, [reconcilePersonFaceCount, reconcilePersonName]);

    const searchPeople = useCallback(async (query: string, limit = 50): Promise<Person[]> => {
        const read = ++peopleReadSequenceRef.current;
        try {
            const res = await readPeoplePage(`/api/persons/page?q=${encodeURIComponent(query)}&limit=${limit}`);
            return Array.isArray(res?.rows)
                ? res.rows
                    .filter((row) => !deletedPeopleRef.current.has(row.personId))
                    .map(mapPersonRow)
                    .map((person) => reconcilePersonName(person, read))
                    .map(reconcilePersonFaceCount)
                    .filter((person) => person.name || (person.faceCount ?? 0) > 0)
                    .slice(0, limit)
                : [];
        } catch {
            return [];
        }
    }, [reconcilePersonFaceCount, reconcilePersonName]);

    // A deep link to a person who isn't in the loaded pages: fetch just that cluster.
    const ensurePerson = useCallback(async (id: string) => {
        if (deletedPeopleRef.current.has(id)) return;
        const read = ++peopleReadSequenceRef.current;
        try {
            const res = await readPeoplePage(`/api/persons/page?ids=${encodeURIComponent(id)}&limit=1`);
            const row = Array.isArray(res?.rows) ? res.rows[0] : undefined;
            if (row && !deletedPeopleRef.current.has(row.personId)) {
                const person = reconcilePersonFaceCount(reconcilePersonName(mapPersonRow(row), read));
                setExtraPeople((prev) => ({ ...prev, [row.personId]: person }));
            }
        } catch {
            // the page shows "no longer exists"
        }
    }, [reconcilePersonFaceCount, reconcilePersonName]);

    // No longer fetched unconditionally on app mount -- see the fetchAlbums
    // comment above; PeoplePage's own mount effect enqueues this instead.

    const reloadPeople = useCallback(() => { void fetchPeople(); }, [fetchPeople]);

    // A person can have tens of thousands of photos: the server returns their faces best-first a page
    // at a time, and the page appends the next one as the user scrolls (no cap on how many can load).
    const PERSON_PAGE = 120;
    const personFaceOffsets = useRef<Record<string, number>>({});
    const [personPaging, setPersonPaging] = useState<Record<string, { total: number; hasMore: boolean }>>({});
    const personLoadingMore = useRef<Record<string, boolean>>({});
    // A person's photos, best face first: extras returns one page of filenames from the person-membership
    // table (a single small partition read, exact total), and one lookup-batch call on the backend turns them
    // into photo records with token-built thumbnails. If the membership endpoint fails, fall back to the
    // person's face list so the page is never empty when the person has faces.
    const fetchPersonPage = useCallback(async (id: string, offset: number) => {
        try {
            const page = await get<{ filenames?: string[]; total?: number; hasMore?: boolean }>(
                `/api/persons/${encodeURIComponent(id)}/photos?offset=${offset}&limit=${PERSON_PAGE}`,
            );
            const names = Array.isArray(page?.filenames) ? page.filenames : [];
            let list: Photo[] = [];
            if (names.length) {
                const res = await post<{ photos?: BackendPhoto[] }>('/api/photos/lookup-batch', { filenames: names, directMedia: Boolean(getCachedMediaToken()) });
                const byName = new Map((res?.photos ?? []).map((p) => [p.filename, p]));
                list = names.map((n) => byName.get(n)).filter((p): p is BackendPhoto => Boolean(p)).map((p) => mapPhoto(p));
            }
            personFaceOffsets.current[id] = offset + names.length;
            setPersonPaging((prev) => ({ ...prev, [id]: { total: page?.total ?? names.length, hasMore: Boolean(page?.hasMore) && names.length > 0 } }));
            return list;
        } catch {
            // fall through to the face list
        }
        const res = await get<{ faces?: PersonFace[]; total?: number; hasMore?: boolean }>(
            `/api/persons/${encodeURIComponent(id)}?offset=${offset}&limit=${PERSON_PAGE}`,
        );
        const faces = Array.isArray(res?.faces) ? res.faces : [];
        personFaceOffsets.current[id] = offset + faces.length;
        setPersonPaging((prev) => ({ ...prev, [id]: { total: res?.total ?? faces.length, hasMore: Boolean(res?.hasMore) && faces.length > 0 } }));
        return facesToPhotos(faces);
    }, []);

    const openPerson = useCallback(async (id: string) => {
        void ensurePerson(id);
        setPersonPhotosLoading(true);
        try {
            personFaceOffsets.current[id] = 0;
            const first = await fetchPersonPage(id, 0);
            setPersonPhotos((prev) => ({ ...prev, [id]: first }));
        } catch {
            setPersonPhotos((prev) => ({ ...prev, [id]: prev[id] ?? [] }));
        } finally {
            setPersonPhotosLoading(false);
        }
    }, [fetchPersonPage, ensurePerson]);

    const loadMorePersonPhotos = useCallback((id: string) => {
        if (personLoadingMore.current[id] || !personPaging[id]?.hasMore) return;
        personLoadingMore.current[id] = true;
        void fetchPersonPage(id, personFaceOffsets.current[id] ?? 0)
            .then((more) => setPersonPhotos((prev) => {
                const have = prev[id] ?? [];
                const seen = new Set(have.map((p) => p.id));
                return { ...prev, [id]: [...have, ...more.filter((p) => !seen.has(p.id))] };
            }))
            .catch(() => setPersonPaging((prev) => ({ ...prev, [id]: { total: prev[id]?.total ?? 0, hasMore: false } })))
            .finally(() => { personLoadingMore.current[id] = false; });
    }, [fetchPersonPage, personPaging]);

    const personPhotosTotal = useCallback((id: string) => personPaging[id]?.total, [personPaging]);
    const personPhotosHasMore = useCallback((id: string) => Boolean(personPaging[id]?.hasMore), [personPaging]);

    const personPhotosById = useCallback((id: string) => applyPendingPhotoCollection(personPhotos[id]), [personPhotos]);

    // Pulls this person's faces out of unnamed clusters (the server's identity
    // propagation). Usually queued on the worker, whose completion notification
    // reports what it added; without a worker it runs inline and answers here.
    const findMoreFaces = useCallback(async (id: string) => {
        const done = pendingToast('Looking for more faces…');
        try {
            const result = await faceService.findPersonFaces(id);
            done();
            if (result?.queued) {
                toast('Looking for more faces. You’ll get a notification when it’s done.');
                if (result.propagateJobId) {
                    trackJob(result.propagateJobId, {
                        label: 'Looking for more faces…',
                        notify: true,
                        onSettled: (view) => {
                            if (view.status !== 'done') return;
                            invalidateLocalPeopleIndex();
                            publishLibraryChange('person-faces-found', ['people'], {});
                            void openPerson(id);
                            void fetchPeople();
                        },
                    });
                }
                return;
            }
            if (result?.skipped === 'not enough anchor faces') {
                toast('This person needs at least 2 faces before more can be found');
                return;
            }
            const found = result?.autoAssignedFaces ?? 0;
            toast(found ? `Added ${found} matching face${found === 1 ? '' : 's'}` : 'No new matching faces found');
            if (found) {
                invalidateLocalPeopleIndex();
                publishLibraryChange('person-faces-found', ['people'], { itemCount: found });
                void openPerson(id);
                void fetchPeople();
            }
        } catch {
            done();
            toast('Couldn’t look for more faces', undefined, undefined, 'error');
        }
    }, [toast, pendingToast, openPerson, fetchPeople]);

    const renamePerson = useCallback((id: string, name: string) => {
        const trimmed = name.trim();
        const previousEdit = personNameEditsRef.current.get(id);
        const serverName = previousEdit ? previousEdit.serverName : people.find((p) => p.id === id)?.name ?? extraPeople[id]?.name ?? null;
        const edit: PersonNameEdit = { name: isNamedLabel(trimmed) ? trimmed : null, saved: false, scope: pendingEditScope(), previous: previousEdit, serverName };
        personNameEditsRef.current.set(id, edit);
        setPeople((prev) => prev.map((p) => (p.id === id ? { ...p, name: edit.name } : p)));
        setExtraPeople((prev) => (prev[id] ? { ...prev, [id]: { ...prev[id], name: edit.name } } : prev));
        invalidateLocalPeopleIndex();
        const done = pendingToast('Saving name…');
        void faceService.labelPerson(id, trimmed).then(() => {
            done();
            if (edit.scope !== pendingEditScope()) return;
            edit.saved = true;
            edit.previous = undefined;
            requestJobPoll();
            publishLibraryChange('person-renamed', ['people'], { itemCount: 1 });
        }).catch(() => {
            done();
            // Mark this edit failed even if a later overlapping rename has
            // since superseded it -- that later edit's own failure handler
            // walks `previous` and must know to skip over it rather than
            // reinstalling a name that never saved either.
            edit.failed = true;
            if (edit.scope !== pendingEditScope() || personNameEditsRef.current.get(id) !== edit) return;
            let restore = edit.previous;
            while (restore?.failed) restore = restore.previous;
            const restoredName = restore ? restore.name : serverName;
            // A surviving predecessor that's already both saved and source-
            // confirmed has nothing left to protect: background reconciliation
            // already landed its (possibly newer, e.g. another client's rename)
            // value straight into the journal, and fetchPeople's "keep a
            // pending rename visible even once it drops off the current page"
            // fallback below reads `edit.name` directly, bypassing
            // applyPendingEdits -- leaving a confirmed-stale shadow entry
            // here would let that fallback reinstate it indefinitely.
            if (restore && !(restore.saved && hasSourceConfirmation('person', id, 'name'))) {
                personNameEditsRef.current.set(id, restore);
            } else {
                personNameEditsRef.current.delete(id);
            }
            // faceService.labelPerson enrolls this rename in the shared
            // pending-edits journal (beginPendingEdit('person', ...)): route
            // through applyPendingEdits rather than setting `restoredName`
            // directly, so that if background reconciliation already
            // confirmed a newer authoritative name there (acceptSourceEdits,
            // e.g. another client's concurrent rename), that wins over our
            // shadow chain's necessarily-older snapshot.
            const restorePerson = (person: Person): Person => {
                const restored = applyPendingEdits('person', id, { ...person, name: restoredName }, undefined, edit.scope);
                return { ...restored, name: isNamedLabel(restored.name ?? '') ? restored.name : null };
            };
            setPeople((prev) => prev.map((p) => (p.id === id ? restorePerson(p) : p)));
            setExtraPeople((prev) => (prev[id] ? { ...prev, [id]: restorePerson(prev[id]) } : prev));
            invalidateLocalPeopleIndex();
            toast('Couldn’t save name', undefined, undefined, 'error');
        });
    }, [people, extraPeople, toast, pendingToast]);

    const mergePeople = useCallback(
        (sourceId: string, targetId: string) => {
            // Optimistically drop the source cluster; the target absorbs it.
            const removed = people.find((p) => p.id === sourceId) ?? extraPeople[sourceId];
            const movedPhotos = personPhotos[sourceId] ?? [];
            deletedPeopleRef.current.add(sourceId);
            setPeople((prev) => prev.filter((p) => p.id !== sourceId));
            // The source cluster is gone, so the header counts drop with it.
            setPeopleTotal((prev) => Math.max(0, prev - 1));
            if (!removed?.name) setPeopleUnnamedTotal((prev) => Math.max(0, prev - 1));
            setExtraPeople((prev) => {
                const next = { ...prev };
                delete next[sourceId];
                if (next[targetId] && removed) next[targetId] = { ...next[targetId], faceCount: (next[targetId].faceCount ?? 0) + (removed.faceCount ?? 0) };
                return next;
            });
            setPeople((prev) => prev.map((p) => (p.id === targetId && removed ? { ...p, faceCount: (p.faceCount ?? 0) + (removed.faceCount ?? 0) } : p)));
            if (movedPhotos.length) {
                setPersonPhotos((prev) => {
                    const target = prev[targetId] ?? [];
                    const seen = new Set(target.map((p) => p.id));
                    const merged = [...target, ...movedPhotos.filter((p) => !seen.has(p.id))];
                    const next = { ...prev, [targetId]: merged };
                    delete next[sourceId];
                    return next;
                });
            } else {
                setPersonPhotos((prev) => {
                    if (!(sourceId in prev)) return prev;
                    const next = { ...prev };
                    delete next[sourceId];
                    return next;
                });
            }
            invalidateLocalPeopleIndex();
            const done = pendingToast('Merging people…');
            void faceService.mergePersons(targetId, [sourceId])
                .then(() => {
                    done();
                    publishLibraryChange('people-merged', ['people'], { itemCount: 2, entityIds: [sourceId] });
                    toast('People merged');
                    void fetchPeople();
                })
                .catch((error: unknown) => {
                    done();
                    deletedPeopleRef.current.delete(sourceId);
                    if (removed) setPeople((prev) => [...prev, removed]);
                    setPeopleTotal((prev) => prev + 1);
                    if (!removed?.name) setPeopleUnnamedTotal((prev) => prev + 1);
                    invalidateLocalPeopleIndex();
                    const target = people.find((p) => p.id === targetId) ?? extraPeople[targetId];
                    toast(failureReason(error, `Couldn’t merge people into ${mergeTargetLabel(target)}`), undefined, undefined, 'error');
                });
        },
        [people, extraPeople, personPhotos, fetchPeople, toast, pendingToast],
    );

    // Multi-select merge from the People grid: several source clusters into
    // one target in a single request (the backend's merge endpoint already
    // accepts multiple mergeIds -- no separate "batch" call needed for a
    // single target).
    const mergePeopleBatch = useCallback(
        (targetId: string, sourceIds: string[]) => {
            const ids = sourceIds.filter((id) => id !== targetId);
            if (!ids.length) return;
            const removedSet = new Set(ids);
            const removed = people.filter((p) => removedSet.has(p.id));
            const movedCount = removed.reduce((sum, p) => sum + (p.faceCount ?? 0), 0);
            ids.forEach((id) => deletedPeopleRef.current.add(id));
            setPeople((prev) => prev.filter((p) => !removedSet.has(p.id)));
            const removedUnnamed = removed.filter((p) => !p.name).length;
            setPeopleTotal((prev) => Math.max(0, prev - ids.length));
            if (removedUnnamed) setPeopleUnnamedTotal((prev) => Math.max(0, prev - removedUnnamed));
            setExtraPeople((prev) => {
                const next = { ...prev };
                for (const id of ids) delete next[id];
                if (next[targetId]) next[targetId] = { ...next[targetId], faceCount: (next[targetId].faceCount ?? 0) + movedCount };
                return next;
            });
            if (movedCount) setPeople((prev) => prev.map((p) => (p.id === targetId ? { ...p, faceCount: (p.faceCount ?? 0) + movedCount } : p)));
            setPersonPhotos((prev) => {
                let changed = false;
                const next = { ...prev };
                const target = next[targetId] ?? [];
                const seen = new Set(target.map((p) => p.id));
                const merged = [...target];
                for (const id of ids) {
                    const sourcePhotos = next[id] ?? [];
                    for (const photo of sourcePhotos) {
                        if (!seen.has(photo.id)) {
                            seen.add(photo.id);
                            merged.push(photo);
                        }
                    }
                    if (id in next) {
                        delete next[id];
                        changed = true;
                    }
                }
                if (changed && merged.length) next[targetId] = merged;
                return changed ? next : prev;
            });
            invalidateLocalPeopleIndex();
            const done = pendingToast(`Merging ${ids.length + 1} people…`);
            void faceService.mergePersons(targetId, ids)
                .then(() => {
                    done();
                    publishLibraryChange('people-merged', ['people'], { itemCount: ids.length + 1, entityIds: ids });
                    toast(`Merged ${ids.length + 1} people`);
                    void fetchPeople();
                })
                .catch((error: unknown) => {
                    done();
                    ids.forEach((id) => deletedPeopleRef.current.delete(id));
                    if (removed.length) setPeople((prev) => [...prev, ...removed]);
                    setPeopleTotal((prev) => prev + ids.length);
                    if (removedUnnamed) setPeopleUnnamedTotal((prev) => prev + removedUnnamed);
                    invalidateLocalPeopleIndex();
                    const target = people.find((p) => p.id === targetId);
                    toast(failureReason(error, `Couldn’t merge ${ids.length + 1} people into ${mergeTargetLabel(target)}`), undefined, undefined, 'error');
                });
        },
        [people, fetchPeople, toast, pendingToast],
    );

    // Deletes a person cluster entirely (their faces become unassigned, not
    // deleted) -- distinct from mergePeople/mergePeopleBatch, which fold one
    // cluster's faces into another rather than dropping them.
    const deletePerson = useCallback((id: string) => {
        const removed = people.find((p) => p.id === id) ?? extraPeople[id];
        deletedPeopleRef.current.add(id);
        setPeople((prev) => prev.filter((p) => p.id !== id));
        if (removed) {
            setPeopleTotal((prev) => Math.max(0, prev - 1));
            if (!removed.name) setPeopleUnnamedTotal((prev) => Math.max(0, prev - 1));
        }
        setExtraPeople((prev) => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        setPersonPhotos((prev) => {
            if (!prev[id]) return prev;
            const next = { ...prev };
            delete next[id];
            return next;
        });
        invalidateLocalPeopleIndex();
        const done = pendingToast('Deleting person…');
        void faceService.deletePersons([id])
            .then(() => {
                done();
                publishLibraryChange('person-deleted', ['people'], { itemCount: 1, entityIds: [id] });
                toast('Person deleted');
            })
            .catch((error: unknown) => {
                done();
                deletedPeopleRef.current.delete(id);
                if (removed) setPeople((prev) => [...prev, removed]);
                if (removed) {
                    setPeopleTotal((prev) => prev + 1);
                    if (!removed.name) setPeopleUnnamedTotal((prev) => prev + 1);
                }
                invalidateLocalPeopleIndex();
                toast(failureReason(error, removed?.name ? `Couldn’t delete “${removed.name}”` : 'Couldn’t delete the person'), undefined, undefined, 'error');
            });
    }, [people, extraPeople, toast, pendingToast]);

    const deletePeopleBatch = useCallback((ids: string[]) => {
        if (!ids.length) return;
        const idSet = new Set(ids);
        const removed = ids
            .map((id) => people.find((p) => p.id === id) ?? extraPeople[id])
            .filter((person): person is Person => Boolean(person));
        idSet.forEach((id) => deletedPeopleRef.current.add(id));
        setPeople((prev) => prev.filter((p) => !idSet.has(p.id)));
        setPeopleTotal((prev) => Math.max(0, prev - removed.length));
        const removedUnnamed = removed.filter((person) => !person.name).length;
        if (removedUnnamed) setPeopleUnnamedTotal((prev) => Math.max(0, prev - removedUnnamed));
        setExtraPeople((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const id of ids) {
                if (id in next) {
                    delete next[id];
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
        setPersonPhotos((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const id of ids) {
                if (id in next) {
                    delete next[id];
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
        invalidateLocalPeopleIndex();
        const done = pendingToast(`Deleting ${removed.length === 1 ? '1 person' : `${removed.length} people`}…`);
        // Put back the people the server did not delete, where the optimistic removal took them from.
        const rollBack = (failedIds: string[]) => {
            const failedSet = new Set(failedIds);
            const back = removed.filter((person) => failedSet.has(person.id));
            failedIds.forEach((id) => deletedPeopleRef.current.delete(id));
            if (back.length) setPeople((prev) => [...prev, ...back.filter((person) => !prev.some((p) => p.id === person.id))]);
            setPeopleTotal((prev) => prev + back.length);
            const backUnnamed = back.filter((person) => !person.name).length;
            if (backUnnamed) setPeopleUnnamedTotal((prev) => prev + backUnnamed);
            invalidateLocalPeopleIndex();
        };
        void faceService.deletePersons(ids)
            .then((result) => {
                done();
                if (result.jobId) {
                    // The server deletes these in the background. The Activity card shows the job until it ends.
                    trackJob(result.jobId, {
                        label: `Deleting ${removed.length === 1 ? '1 person' : `${removed.length} people`}…`,
                        onSettled: (view) => {
                            const failedCount = view.failedItems ?? 0;
                            if (view.status === 'failed') {
                                rollBack(ids);
                                toast('Couldn’t delete people', undefined, undefined, 'error');
                                return;
                            }
                            if (failedCount) {
                                void (view.hasFailedList ? fetchFailedItems(view.jobId) : Promise.resolve([])).then((failedIds) => {
                                    if (failedIds.length) rollBack(failedIds);
                                    invalidateLocalPeopleIndex();
                                });
                                toast(`Deleted ${Math.max(0, ids.length - failedCount)} of ${ids.length}; ${failedCount} couldn’t be deleted`, undefined, undefined, 'error');
                            } else {
                                toast(`Deleted ${removed.length} ${removed.length === 1 ? 'person' : 'people'}`);
                            }
                            publishLibraryChange('people-deleted', ['people'], { itemCount: ids.length - failedCount, entityIds: ids });
                        },
                    });
                    return;
                }
                publishLibraryChange('people-deleted', ['people'], { itemCount: ids.length, entityIds: ids });
                toast(`Deleted ${removed.length} ${removed.length === 1 ? 'person' : 'people'}`);
            })
            .catch(() => {
                done();
                rollBack(ids);
                toast('Couldn’t delete people', undefined, undefined, 'error');
            });
    }, [people, extraPeople, toast, pendingToast]);

    // Approves merge suggestions in one request. Ten pairs or more run as a server job.
    const mergeSuggestionsBatch = useCallback((pairs: Array<{ targetPersonId: string; mergeIds: string[] }>) => {
        const wanted = pairs
            .map((pair) => ({ targetPersonId: pair.targetPersonId, mergeIds: pair.mergeIds.filter((id) => id !== pair.targetPersonId) }))
            .filter((pair) => pair.mergeIds.length);
        if (!wanted.length) return;
        const sourceIdsOf = (list: typeof wanted) => list.flatMap((pair) => pair.mergeIds);
        const allSourceIds = sourceIdsOf(wanted);
        const removedSet = new Set(allSourceIds);
        const removed = people.filter((p) => removedSet.has(p.id));
        const removedUnnamed = removed.filter((p) => !p.name).length;
        allSourceIds.forEach((id) => deletedPeopleRef.current.add(id));
        setPeople((prev) => prev.filter((p) => !removedSet.has(p.id)));
        setPeopleTotal((prev) => Math.max(0, prev - removed.length));
        if (removedUnnamed) setPeopleUnnamedTotal((prev) => Math.max(0, prev - removedUnnamed));
        invalidateLocalPeopleIndex();
        const label = `Merging ${plural(wanted.length, 'pair')}…`;
        const done = pendingToast(label);
        // Put back the people of the pairs the server did not merge.
        const rollBack = (failedTargetIds: string[]) => {
            const failedSet = new Set(failedTargetIds);
            const failedSources = new Set(sourceIdsOf(wanted.filter((pair) => failedSet.has(pair.targetPersonId))));
            const back = removed.filter((person) => failedSources.has(person.id));
            failedSources.forEach((id) => deletedPeopleRef.current.delete(id));
            if (back.length) setPeople((prev) => [...prev, ...back.filter((person) => !prev.some((p) => p.id === person.id))]);
            setPeopleTotal((prev) => prev + back.length);
            const backUnnamed = back.filter((person) => !person.name).length;
            if (backUnnamed) setPeopleUnnamedTotal((prev) => prev + backUnnamed);
            invalidateLocalPeopleIndex();
        };
        const failedMessage = (failedCount: number) => `Merged ${Math.max(0, wanted.length - failedCount)} of ${wanted.length}; ${failedCount} couldn’t be merged`;
        void faceService.mergePersonsBatch(wanted)
            .then((result) => {
                done();
                if (result.jobId) {
                    // The server merges these in the background. The Activity card shows the job until it ends.
                    trackJob(result.jobId, {
                        label,
                        onSettled: (view) => {
                            const failedCount = view.failedItems ?? 0;
                            if (view.status === 'failed') {
                                rollBack(wanted.map((pair) => pair.targetPersonId));
                                toast(`Couldn’t merge ${plural(wanted.length, 'suggested pair')}`, undefined, undefined, 'error');
                                return;
                            }
                            if (failedCount) {
                                void (view.hasFailedList ? fetchFailedItems(view.jobId) : Promise.resolve([])).then((failedIds) => {
                                    if (failedIds.length) rollBack(failedIds);
                                    void fetchPeople();
                                });
                                toast(failedMessage(failedCount), undefined, undefined, 'error');
                            } else {
                                toast(`Merged ${plural(wanted.length, 'pair')}`);
                            }
                            publishLibraryChange('people-merged', ['people'], { itemCount: allSourceIds.length - failedCount, entityIds: allSourceIds });
                            void fetchPeople();
                        },
                    });
                    return;
                }
                const failedTargets = (result.results ?? []).filter((r) => !r.success).map((r) => r.targetPersonId);
                if (failedTargets.length) {
                    rollBack(failedTargets);
                    toast(failedMessage(failedTargets.length), undefined, undefined, 'error');
                } else {
                    toast(`Merged ${plural(wanted.length, 'pair')}`);
                }
                publishLibraryChange('people-merged', ['people'], { itemCount: allSourceIds.length, entityIds: allSourceIds });
                void fetchPeople();
            })
            .catch((error: unknown) => {
                done();
                rollBack(wanted.map((pair) => pair.targetPersonId));
                toast(failureReason(error, `Couldn’t merge ${plural(wanted.length, 'suggested pair')}`), undefined, undefined, 'error');
            });
    }, [people, fetchPeople, toast, pendingToast]);

    // Removes faces from the library in one request. 500 faces or more run as a server job.
    // The store keeps no face list, so nothing changes on screen before the answer.
    const removeFacesBatch = useCallback((faceIds: string[]) => {
        if (!faceIds.length) return;
        const label = `Removing ${plural(faceIds.length, 'face')}…`;
        const done = pendingToast(label);
        void faceService.deleteFaces(faceIds)
            .then((result) => {
                done();
                if (result.jobId) {
                    trackJob(result.jobId, {
                        label,
                        onSettled: (view) => {
                            const failedCount = view.failedItems ?? 0;
                            if (view.status === 'failed') toast(`Couldn’t remove ${plural(faceIds.length, 'face')}`, undefined, undefined, 'error');
                            else if (failedCount) toast(`Removed ${Math.max(0, faceIds.length - failedCount)} of ${faceIds.length}; ${failedCount} couldn’t be removed`, undefined, undefined, 'error');
                            else toast(`Removed ${plural(faceIds.length, 'face')}`);
                            publishLibraryChange('people-deleted', ['people'], { itemCount: faceIds.length - failedCount, entityIds: faceIds });
                            void fetchPeople();
                        },
                    });
                    return;
                }
                if (result.errors.length) toast(`Removed ${result.deleted.length} of ${faceIds.length}; ${result.errors.length} couldn’t be removed`, undefined, undefined, 'error');
                else toast(`Removed ${plural(result.deleted.length, 'face')}`);
                publishLibraryChange('people-deleted', ['people'], { itemCount: result.deleted.length, entityIds: result.deleted });
                void fetchPeople();
            })
            .catch((error: unknown) => {
                done();
                toast(failureReason(error, `Couldn’t remove ${plural(faceIds.length, 'face')}`), undefined, undefined, 'error');
            });
    }, [fetchPeople, toast, pendingToast]);

    const applyExternalPeopleRemoval = useCallback((ids: string[]) => {
        if (!ids.length) return;
        const removed = new Set(ids);
        ids.forEach((id) => deletedPeopleRef.current.add(id));
        setPeople((prev) => prev.filter((person) => !removed.has(person.id)));
        setExtraPeople((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const id of ids) {
                if (id in next) {
                    delete next[id];
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
        setPersonPhotos((prev) => {
            let changed = false;
            const next = { ...prev };
            for (const id of ids) {
                if (id in next) {
                    delete next[id];
                    changed = true;
                }
            }
            return changed ? next : prev;
        });
    }, []);

    const fetchMembers = useCallback(async () => {
        setMembersLoading(true);
        try {
            const res = await library.getMembers();
            setMembers(res.members ?? []);
            setPendingInvites(res.pendingInvites ?? []);
            setReceivedInvites(res.invitationsForYou ?? []);
            setLibraryName(res.name ?? '');
            setIsOwner(Boolean(res.isOwner));
            setMaxMembers(res.maxMembers ?? 15);
        } catch {
            // keep whatever we have on transient failures
        } finally {
            setMembersLoading(false);
        }
    }, []);

    // No longer fetched unconditionally on app mount -- see the fetchAlbums
    // comment above; SharingPage's own mount effect enqueues this instead
    // (it used to ALSO call reloadMembers() itself on its own mount, so
    // visiting Sharing actually fetched members twice -- once here, once
    // there).

    const reloadMembers = useCallback(() => { void fetchMembers(); }, [fetchMembers]);

    const invite = useCallback((email: string, targetType: 'join' | 'fresh') => {
        const done = pendingToast(`Sending invite to ${email}…`);
        void library.sendInvite(email, targetType)
            .then(() => { done(); toast(`Invite sent to ${email}`); void fetchMembers(); })
            .catch((err) => { done(); toast(err instanceof Error ? err.message : 'Couldn’t send invite', undefined, undefined, 'error'); });
    }, [fetchMembers, toast, pendingToast]);

    const revokeInvite = useCallback((inviteId: string) => {
        setPendingInvites((prev) => prev.filter((p) => p.inviteId !== inviteId));
        const done = pendingToast('Revoking invitation…');
        void library.revokePendingInvite(inviteId)
            .then(() => { done(); toast('Invitation revoked'); })
            .catch(() => { done(); toast('Couldn’t revoke invite', undefined, undefined, 'error'); void fetchMembers(); });
    }, [fetchMembers, toast, pendingToast]);

    const removeMember = useCallback((userId: string) => {
        setMembers((prev) => prev.filter((m) => m.userId !== userId));
        const done = pendingToast('Removing member…');
        void library.removeMember(userId)
            .then(() => { done(); toast('Member removed'); })
            .catch(() => { done(); toast('Couldn’t remove member', undefined, undefined, 'error'); void fetchMembers(); });
    }, [fetchMembers, toast, pendingToast]);

    const renameLibrary = useCallback((name: string) => {
        const trimmed = name.trim();
        if (!trimmed) return;
        const previous = libraryName;
        setLibraryName(trimmed);
        const done = pendingToast('Renaming library…');
        void library.renameLibrary(trimmed)
            .then(() => { done(); toast('Library renamed'); })
            .catch(() => { done(); setLibraryName(previous); toast('Couldn’t rename library', undefined, undefined, 'error'); });
    }, [libraryName, toast, pendingToast]);

    // While the people list is unavailable (server still building it), retry quietly every 10 s.
    useEffect(() => {
        if (!peopleUnavailable) return undefined;
        const timer = window.setTimeout(() => { void fetchPeople(); }, 10000);
        return () => window.clearTimeout(timer);
    }, [peopleUnavailable, fetchPeople, people.length]);

    // Handover from the just-uploaded overlay to the index-backed list. Runs after every
    // fetched-list change, so it also follows the reload an index-ready event starts. Only a
    // sort index that actually contains a filename may retire its overlay tile; a server-paged
    // library has no whole-library index to ask, so there only the loaded pages retire it.
    // Keyed on the fetched list only: a new upload is by definition not indexed yet, so
    // re-checking the whole sort index on every added file would be pure cost.
    const justUploadedRef = useRef(justUploaded);
    justUploadedRef.current = justUploaded;
    useEffect(() => {
        const pending = justUploadedRef.current;
        if (!pending.length) return;
        const loaded = new Set(indexedPhotos.map((p) => p.id));
        const landed = pending.filter((e) => loaded.has(e.filename)).map((e) => e.filename);
        if (landed.length) removeJustUploaded(landed);
        if (isServerPagedLibrary()) return;
        void settleJustUploaded(async (names) => {
            const rows = await getLocalSortIndex();
            if (!rows) return null;
            const have = new Set(rows.map((r) => r.filename));
            return new Set(names.filter((n) => have.has(n)));
        });
    }, [indexedPhotos]);

    // The server finished preparing the library: pull in what was missing while it built.
    useEffect(() => onIndexReady(() => {
        reloadPhotos();
        void fetchTimeline();
        void fetchPeople();
        void fetchAlbums(true);
        void fetchExplore();
    }), [reloadPhotos, fetchTimeline, fetchPeople, fetchAlbums, fetchExplore]);

    const value = useMemo<Store>(
        () => ({
            route,
            photos,
            albums,
            people,
            members,
            pendingInvites,
            receivedInvites,
            libraryName,
            isOwner,
            maxMembers,
            membersLoading,
            places: placesState,
            things: thingsState,
            suggestions: SUGGESTIONS,
            trash,
            trashLoading,
            albumTrash,
            albumTrashLoading,
            selection,
            viewer,
            toasts,
            photosLoading,
            hasMorePhotos,
            totalPhotos: totalPhotos == null ? null : totalPhotos + overlayExtra.length,
            loadMorePhotos,
            reloadPhotos,
            applyExternalPhotoDeleteCount: applyPhotoDeleteCount,
            mediaFilter,
            setMediaFilter,
            galleryFilters,
            setGalleryRating,
            setGalleryLikedOnly,
            jumpToGalleryDate,
            captureRange,
            setCaptureRange,
            timeline,
            exploreLoading,
            reloadExplore,
            fetchExplore,
            photoById,
            photosByIds,
            albumById,
            personById,
            registerPhotos,
            navigate,
            toggleSelect,
            selectMany,
            clearSelection,
            selectMode,
            setSelectMode,
            openViewer,
            closeViewer,
            viewerStep,
            focusPhoto,
            ratePhotos,
            setPhotoDate,
            toggleLike,
            applyPhotoRotation,
            savePhotoRotation,
            deletePhotos,
            restorePhotos,
            restoreAllTrash,
            purgePhoto,
            purgeAllTrash,
            reloadTrash,
            reloadAlbumTrash,
            restoreAlbum,
            purgeAlbum,
            albumsLoading,
            reloadAlbums,
            fetchAlbums,
            openAlbum,
            isAlbumMissing,
            isAlbumOpenFailed,
            isAlbumOpenTerminal,
            albumPhotosById,
            isAlbumPhotosLoading,
            loadMoreAlbumPhotos,
            albumPhotosTotal,
            albumPhotosHasMore,
            createAlbum,
            autoCreateAlbum,
            renameAlbum,
            addPhotosToAlbum,
            removePhotosFromAlbum,
            deleteAlbum,
            deleteAlbums,
            shareAlbum,
            revokeAlbum,
            peopleLoading, peopleTotal, peopleUnnamedTotal, peopleHasMore, peopleUnavailable, loadMorePeople, searchPeople,
            reloadPeople,
            fetchPeople,
            openPerson,
            personPhotosById,
            personPhotosTotal,
            personPhotosHasMore,
            loadMorePersonPhotos,
            personPhotosLoading,
            renamePerson,
            findMoreFaces,
            mergePeople,
            mergePeopleBatch,
            deletePerson,
            deletePeopleBatch,
            mergeSuggestionsBatch,
            removeFacesBatch,
            applyExternalPeopleRemoval,
            reloadMembers,
            fetchMembers,
            invite,
            revokeInvite,
            removeMember,
            renameLibrary,
            toast,
            pendingToast,
            dismissToast,
        }),
        [
            route, photos, albums, people, members, pendingInvites, receivedInvites, libraryName, isOwner, maxMembers, membersLoading,
            placesState, thingsState, trash, trashLoading, albumTrash, albumTrashLoading, selection, selectMode, viewer, toasts,
            photosLoading, hasMorePhotos, totalPhotos, overlayExtra.length, loadMorePhotos, reloadPhotos, applyPhotoDeleteCount,
            mediaFilter, setMediaFilter, galleryFilters, setGalleryRating, setGalleryLikedOnly, jumpToGalleryDate, captureRange, setCaptureRange, timeline,
            exploreLoading, reloadExplore, fetchExplore,
            photoById, photosByIds, albumById, personById, registerPhotos, navigate, toggleSelect, selectMany,
            clearSelection, setSelectMode, openViewer, closeViewer, viewerStep, focusPhoto, ratePhotos, setPhotoDate, toggleLike, applyPhotoRotation, savePhotoRotation, deletePhotos,
            restorePhotos, restoreAllTrash, purgePhoto, purgeAllTrash, reloadTrash,
            reloadAlbumTrash, restoreAlbum, purgeAlbum,
            albumsLoading, reloadAlbums, fetchAlbums, openAlbum, isAlbumMissing, isAlbumOpenFailed, isAlbumOpenTerminal, albumPhotosById, isAlbumPhotosLoading, loadMoreAlbumPhotos, albumPhotosTotal, albumPhotosHasMore,
            createAlbum, autoCreateAlbum, renameAlbum, addPhotosToAlbum, removePhotosFromAlbum, deleteAlbum, deleteAlbums, shareAlbum, revokeAlbum,
            peopleLoading, peopleTotal, peopleUnnamedTotal, peopleHasMore, peopleUnavailable, loadMorePeople, searchPeople, reloadPeople, fetchPeople, openPerson, personPhotosById, personPhotosTotal, personPhotosHasMore, loadMorePersonPhotos, personPhotosLoading,
            renamePerson, findMoreFaces, mergePeople, mergePeopleBatch, deletePerson, deletePeopleBatch, mergeSuggestionsBatch, removeFacesBatch, applyExternalPeopleRemoval, reloadMembers, fetchMembers, invite, revokeInvite,
            removeMember, renameLibrary, toast, pendingToast, dismissToast,
        ],
    );

    return <StoreContext.Provider value={value}>{children}</StoreContext.Provider>;
};

export const useStore = (): Store => {
    const ctx = useContext(StoreContext);
    if (!ctx) throw new Error('useStore must be used inside StoreProvider');
    return ctx;
};
