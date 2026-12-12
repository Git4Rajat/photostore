import { useEffect, useRef, useState } from 'react';
import { get, post, resolveApiUrl } from '../../services/apiClient';
import { isAuthEnabled } from '../../services/authClient';
import { fetchProtectedBlobUrl, fetchProtectedBlobUrlWithProgress, ProtectedFetchError } from '../../services/imageClient';
import { getCachedThumbnailAccessUrl, resolveThumbnailAccessUrls } from '../../services/thumbnailAccessCache';
import { resolveMediaAccessUrls } from '../../services/mediaAccessCache';
import { getCachedSortOriginal, getCachedSortPreview, getCachedSortThumb } from '../../services/localSortIndex';
import { getCachedMediaToken, getMediaToken, imageUrlForBlob, previewUrlForBlob, resignMediaUrls, thumbnailUrlForBlob } from '../../services/mediaToken';
import { isHttpUrl, shouldFetchScopedThumbnail } from '../../components/shared/PhotoTile';
import { isRawFilename, isVideoFilename } from '../../utils/photoDisplay';
import { composeTileImage, type TileImage } from '../../utils/tileImage';
import type { Photo } from './types';

// Image resolution for the prototype's tiles and viewer. Deliberately thin:
// all the real logic (which formats need a scoped access token, how a SAS URL
// differs from a backend-proxy path, batched token minting) already lives in
// components/shared/PhotoTile + services/thumbnailAccessCache + imageClient, so
// we reuse those instead of duplicating the rules.

/** Directly-loadable thumbnail source when no scoped access token is needed. */
const directThumbnailSource = (photo: Photo): string | undefined => {
    // Same URL the gallery uses (container token + sort-index blob name) whenever both are
    // loaded, so a thumbnail already fetched on another page is a browser-cache hit instead
    // of a second download through a per-photo SAS link.
    const tokenUrl = thumbnailUrlForBlob(getCachedSortThumb(photo.filename), getCachedMediaToken());
    if (tokenUrl) {
        return tokenUrl;
    }
    if (!photo.thumbnailUrl) {
        return undefined;
    }
    if (photo.thumbnailUrl.startsWith('blob:')) {
        return photo.thumbnailUrl;
    }
    return isHttpUrl(photo.thumbnailUrl) ? photo.thumbnailUrl : resolveApiUrl(photo.thumbnailUrl);
};

/**
 * Resolves a whole page of photos to loadable thumbnail `src` strings keyed by
 * filename. Most photos carry a direct SAS URL and need no round trip; the
 * formats that do (HEIC/CR3/video, per shouldFetchScopedThumbnail) get their
 * access tokens minted in ONE batched request per page — mirrors PhotoGallery.
 */
export function usePhotoThumbnails(photos: Photo[]): Record<string, string> {
    const [scoped, setScoped] = useState<Record<string, string>>({});
    const resolvedRef = useRef<Set<string>>(new Set());
    // Results are kept even when the list has moved on by the time they arrive (the viewer steps on
    // before a neighbour's thumbnail is minted); only an unmounted hook drops them.
    const mountedRef = useRef(true);
    useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
    const key = photos.map((p) => p.filename).join('|');

    useEffect(() => {
        if (!isAuthEnabled()) {
            return;
        }
        const need = photos
            // A not-yet-indexed upload has no server thumbnail to mint a URL for.
            .filter((p) => !p.pendingIndex)
            .filter((p) => shouldFetchScopedThumbnail(p.filename, p.thumbnailUrl))
            .filter((p) => !thumbnailUrlForBlob(getCachedSortThumb(p.filename), getCachedMediaToken()))
            .map((p) => p.filename)
            .filter((filename) => !resolvedRef.current.has(filename));
        if (need.length === 0) {
            return;
        }
        need.forEach((filename) => resolvedRef.current.add(filename));
        void resolveThumbnailAccessUrls(need).then((map) => {
            // A thumbnail that is not made yet resolves empty: let a later render ask again.
            need.forEach((filename) => { if (!map.get(filename)) resolvedRef.current.delete(filename); });
            if (!mountedRef.current || map.size === 0) {
                return;
            }
            setScoped((prev) => {
                const next = { ...prev };
                map.forEach((url, filename) => {
                    if (url) {
                        next[filename] = url;
                    }
                });
                return next;
            });
        });
        return undefined;
    }, [key]); // eslint-disable-line react-hooks/exhaustive-deps

    const out: Record<string, string> = {};
    for (const photo of photos) {
        const tokenUrl = thumbnailUrlForBlob(getCachedSortThumb(photo.filename), getCachedMediaToken());
        if (tokenUrl) {
            out[photo.filename] = tokenUrl;
        } else if (photo.pendingIndex) {
            if (photo.thumbnailUrl) out[photo.filename] = photo.thumbnailUrl;
        } else if (shouldFetchScopedThumbnail(photo.filename, photo.thumbnailUrl)) {
            // The gallery grid has usually resolved this one already: read its cache now rather than after a round trip.
            const url = scoped[photo.filename] || getCachedThumbnailAccessUrl(photo.filename);
            if (url) {
                out[photo.filename] = url;
            }
        } else {
            const direct = directThumbnailSource(photo);
            if (direct) {
                out[photo.filename] = direct;
            }
        }
    }
    return out;
}

export type { TileImage } from '../../utils/tileImage';

interface RecoveringImage { forSrc: string; forSrcSet?: string; src: string; srcSet?: string; retried: boolean; pending: boolean; broken: boolean; fellBack?: boolean }

/**
 * A tile image that survives its media token expiring. On the first load error
 * it re-signs its URLs with the current token (refreshing a stale one) and
 * tries again; only an image that still fails, or one already carrying the
 * current signature (a thumbnail not made yet), is given up as broken. Hidden
 * while it retries so no broken-image icon flashes.
 */
export function useRecoveringImage(src: string, srcSet?: string, fallbackSrc?: string) {
    const [state, setState] = useState<RecoveringImage>({ forSrc: src, forSrcSet: srcSet, src, srcSet, retried: false, pending: false, broken: false });
    // New inputs (another photo, or a URL that is ready now) start over.
    const current = state.forSrc === src && state.forSrcSet === srcSet
        ? state
        : { forSrc: src, forSrcSet: srcSet, src, srcSet, retried: false, pending: false, broken: false };
    // The photo list's own thumbnail link is tried last. The sort index can name a legacy
    // blob that was never written (a row built before the derivative existed), so a link
    // built from it 404s even with a fresh token while this one works.
    const canFallBack = (from: RecoveringImage) => Boolean(fallbackSrc) && !from.fellBack && fallbackSrc !== from.src;
    const fallBack = (from: RecoveringImage): RecoveringImage => ({ ...from, src: fallbackSrc as string, srcSet: undefined, retried: true, pending: false, broken: false, fellBack: true });
    const onError = () => {
        if (current.retried) {
            setState(canFallBack(current) ? fallBack(current) : { ...current, pending: false, broken: true });
            return;
        }
        setState({ ...current, retried: true, pending: true });
        void resignMediaUrls(current.src, current.srcSet).then((next) => {
            setState((prev) => {
                if (prev.forSrc !== current.forSrc || prev.forSrcSet !== current.forSrcSet) return prev;
                if (next) return { ...prev, ...next, pending: false };
                return canFallBack(prev) ? fallBack(prev) : { ...prev, pending: false, broken: true };
            });
        });
    };
    return { src: current.src, srcSet: current.srcSet, pending: current.pending, broken: current.broken, onError };
}

/** The photo list's own (per-photo signed) thumbnail link, used when the index-built link fails. */
export const fallbackThumbnailSource = (photo: Photo): string | undefined => (
    photo.thumbnailUrl && isHttpUrl(photo.thumbnailUrl) ? photo.thumbnailUrl : undefined
);

/** The tile image for an app photo: its thumbnail, turned as the user rotated it (see composeTileImage). */
export const tileImage = (photo: Photo, thumbSrc: string | undefined): TileImage | null => composeTileImage(
    thumbSrc, photo.rotation, photo.thumbnailRotation,
);

// Direct container-token URL for one of a photo's media tiers, or '' when the
// blob name or token isn't known client-side yet. A legacy photo's tiers share
// its physical blob name (just a different container/prefix, see
// /api/photos/media-token); a photo whose thumbnail is a versioned derivative
// gets its preview and original names from the sort index instead.
const directMediaUrl = (kind: 'preview' | 'image' | 'thumbnail', filename: string): string => {
    const blob = getCachedSortThumb(filename);
    const token = getCachedMediaToken();
    if (!blob || !token) {
        return '';
    }
    if (kind === 'thumbnail') return thumbnailUrlForBlob(blob, token);
    if (kind === 'preview') return previewUrlForBlob(getCachedSortPreview(filename) || blob, token);
    return imageUrlForBlob(getCachedSortOriginal(filename) || blob, token);
};

// True when the direct URL for this tier came from a name the sort index carries
// for a versioned photo, which goes stale if the photo is reprocessed or
// replaced after the index was loaded.
const fromVersionedName = (kind: 'preview' | 'image' | 'thumbnail', filename: string): kind is 'preview' | 'image' => (
    (kind === 'preview' && Boolean(getCachedSortPreview(filename)))
    || (kind === 'image' && Boolean(getCachedSortOriginal(filename)))
);

// Resolves one of a photo's media tiers to a loadable URL. Prefers the direct
// container-token URL (zero backend calls, the common case once the sort
// index/media token are warm -- see directMediaUrl); falls back to the
// batched/cached access-batch resolvers only when the blob name isn't known
// client-side yet (a very recently uploaded file whose sort-index row hasn't
// synced, or proxy mode with no SAS token at all).
//
// Deliberately doesn't check *_status first: a direct URL for a not-yet-
// generated blob 404s, and the caller (useMainMedia) treats that as "still
// generating" and retries with backoff instead of asking this backend whether
// it's ready first -- that status check used to be the dominant source of
// /api/photos/access-batch traffic (see the 2026-10-09 HAR investigation).
const accessUrl = async (kind: 'preview' | 'image' | 'thumbnail', filename: string): Promise<string> => {
    const direct = directMediaUrl(kind, filename);
    if (direct) {
        return direct;
    }
    const map = kind === 'thumbnail'
        ? await resolveThumbnailAccessUrls([filename])
        : await resolveMediaAccessUrls(kind, [filename]);
    return map.get(filename) || '';
};

/**
 * Fire-and-forget cache warm for the viewer's neighbor photos (see
 * PhotoViewer.tsx's preload effect): resolves 'preview' URLs for whichever of
 * the given filenames aren't already cached, in one batched call, so
 * navigating to them next/prev finds the URL already resolved instead of
 * triggering a fresh backend round trip. Never throws -- resolveMediaAccessUrls
 * already degrades to '' per filename on failure.
 *
 * Filenames that already resolve to a direct container-token URL (the common
 * case once the sort index/media token are warm) are skipped entirely --
 * there's nothing to "preload" via access-batch for those, since the viewer
 * will construct the same URL itself on arrival. Without this, every
 * neighbor-preload call hit access-batch unconditionally regardless of
 * whether a direct URL was already resolvable, which is what was still
 * showing up as per-photo access-batch traffic even after useMainMedia
 * itself was switched to direct-first resolution (confirmed live via a HAR:
 * 21 calls, all preview-tier, all for formats whose preview isn't generated
 * yet -- i.e. this path, not useMainMedia's own resolution).
 */
export function preloadMediaAccessUrls(filenames: string[]): void {
    const targets = filenames.filter((f) => Boolean(f) && !directMediaUrl('preview', f));
    if (targets.length === 0) {
        return;
    }
    void resolveMediaAccessUrls('preview', targets);
}

// How long to wait before re-attempting a tier whose blob 404'd (not
// generated yet), and how many times -- ~1 minute of backoff total before
// giving up and showing the terminal "unavailable" state. A 404 is the
// expected, common case for a photo opened moments after upload; genuinely
// unsupported/corrupt files settle into 'unavailable' once these are
// exhausted instead of retrying forever.
const PENDING_RETRY_DELAYS_MS = [4000, 8000, 16000, 32000];

// Tries each media tier's direct/resolved URL in order, falling through to the
// next tier on a 404 (not generated yet) instead of giving up immediately --
// e.g. a photo whose preview isn't ready yet but whose thumbnail already is
// still shows *something*. Returns '' (not an error) when every tier 404'd
// this round; re-throws any non-404 failure (network/auth/decode error) so
// the caller can fail fast instead of retrying something that can't succeed.
const fetchFirstAvailableTier = async (
    order: Array<'preview' | 'image' | 'thumbnail'>,
    filename: string,
    fallbackUrl: string | undefined,
    fullRes: boolean,
    signal: AbortSignal,
    onProgress: (loadedBytes: number, totalBytes: number) => void,
): Promise<string> => {
    const fetchOne = (target: string) => (fullRes
        ? fetchProtectedBlobUrlWithProgress(target, { signal, onProgress })
        : fetchProtectedBlobUrl(target));

    // A 401/403 means the token baked into a direct URL was rejected server-
    // side despite the local cache still thinking it was fresh (clock skew,
    // or the background auto-refresh -- see mediaToken.ts -- not having run
    // yet). Force a real refresh and re-resolve the SAME tier once with a
    // freshly signed URL before giving up; retrying the stale `target`
    // string itself could never succeed, since its signature doesn't change.
    const fetchWithAuthRetry = async (kind: 'preview' | 'image' | 'thumbnail', target: string): Promise<string> => {
        try {
            return await fetchOne(target);
        } catch (err) {
            if (err instanceof ProtectedFetchError && (err.status === 401 || err.status === 403)) {
                await getMediaToken(true);
                const refreshed = await accessUrl(kind, filename);
                if (refreshed && refreshed !== target) {
                    return fetchOne(refreshed);
                }
            }
            throw err;
        }
    };

    const isNotFound = (err: unknown) => err instanceof ProtectedFetchError && err.status === 404;
    for (const kind of order) {
        const target = await accessUrl(kind, filename);
        if (!target) continue;
        try {
            return await fetchWithAuthRetry(kind, target);
        } catch (err) {
            if (!isNotFound(err)) throw err;
        }
        // A versioned name from an older sort index can point at a blob that a
        // later reprocessing replaced. Ask the backend, which reads the current
        // metadata, before falling through to a bigger tier.
        if (!fromVersionedName(kind, filename)) continue;
        const signed = (await resolveMediaAccessUrls(kind, [filename])).get(filename);
        if (!signed || signed === target) continue;
        try {
            return await fetchOne(signed);
        } catch (err) {
            if (!isNotFound(err)) throw err;
        }
    }
    if (fallbackUrl && isHttpUrl(fallbackUrl)) {
        try {
            return await fetchOne(fallbackUrl);
        } catch (err) {
            if (!(err instanceof ProtectedFetchError && err.status === 404)) throw err;
        }
    }
    return '';
};

// Preview blobs fetched ahead of the viewer. Stepping to a photo whose preview is already here shows it
// at once (no fetch, no spinner), and the swipe's neighbour tile uses the very same picture, so nothing
// changes when it lands. The map owns the object URLs: the viewer never revokes one it got from here.
// Insertion order is recency order; a read moves the entry to the back, so the photo on screen and its
// neighbours (read every render) are the last to be evicted.
const PREVIEW_CACHE_MAX = 16;
const previewCache = new Map<string, string>();
const previewInflight = new Map<string, Promise<string>>();
const previewListeners = new Set<() => void>();

export const getCachedPreview = (filename: string): string | undefined => {
    const url = previewCache.get(filename);
    if (url) {
        previewCache.delete(filename);
        previewCache.set(filename, url);
    }
    return url;
};

/** Fetches the preview tier of each photo into the cache (one request each, in the given order). Never throws. */
export function prefetchPreviews(filenames: string[]): void {
    for (const filename of filenames) {
        if (!filename || isVideoFilename(filename) || previewCache.has(filename) || previewInflight.has(filename)) continue;
        const job = fetchFirstAvailableTier(['preview'], filename, undefined, false, new AbortController().signal, () => {})
            .catch(() => '')
            .then((url) => {
                previewInflight.delete(filename);
                if (!url) return '';
                previewCache.set(filename, url);
                while (previewCache.size > PREVIEW_CACHE_MAX) {
                    const oldest = previewCache.keys().next().value as string;
                    URL.revokeObjectURL(previewCache.get(oldest)!);
                    previewCache.delete(oldest);
                }
                previewListeners.forEach((notify) => notify());
                return url;
            });
        previewInflight.set(filename, job);
    }
}

/** Prefetches these photos' previews and returns the ones that have arrived, re-rendering as more do. */
export function usePreviewPrefetch(photos: Photo[]): Record<string, string> {
    const [, bump] = useState(0);
    useEffect(() => {
        const notify = () => bump((n) => n + 1);
        previewListeners.add(notify);
        return () => { previewListeners.delete(notify); };
    }, []);
    const key = photos.map((p) => p.filename).join('|');
    useEffect(() => {
        // Not-yet-indexed uploads have no server preview to fetch.
        prefetchPreviews(photos.filter((p) => !p.pendingIndex).map((p) => p.filename));
    }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
    const out: Record<string, string> = {};
    for (const photo of photos) {
        const url = previewCache.get(photo.filename);
        if (url) out[photo.filename] = url;
    }
    return out;
}

/**
 * Resolves the viewer image for a photo to an object URL, revoking it on
 * change/unmount. In preview mode it prefers the shrunk preview tier and falls
 * back through the full image and finally a scoped thumbnail, so formats whose
 * preview blob isn't ready yet (HEIC/CR3/video) still show *something* instead
 * of a blank stage. `fullRes` flips the order to fetch the original first — used
 * by the viewer's "Full res" button.
 *
 * Every tier is attempted directly (no "is it ready" backend call first --
 * see accessUrl/directMediaUrl); a blob that 404s because it isn't generated
 * yet retries with backoff (`status: 'pending'`) instead of giving up, and
 * settles into a terminal `status: 'unavailable'` once retries are exhausted
 * or a non-404 error occurs, so the caller can show a graceful message instead
 * of an endless spinner.
 */
export interface MainMediaState {
    url: string | undefined;
    /** True while a `fullRes` fetch is in flight (drives the FR button's loading ring). */
    loading: boolean;
    /** 0-100 download progress for the in-flight `fullRes` fetch. */
    progress: number;
    /** 'pending': not generated yet, retrying with backoff. 'unavailable': gave up (terminal). undefined: normal. */
    status?: 'pending' | 'unavailable';
}

export function useMainMedia(photo?: Photo | null, fullRes = false): MainMediaState {
    const [url, setUrl] = useState<string | undefined>(undefined);
    const [loading, setLoading] = useState(false);
    const [progress, setProgress] = useState(0);
    const [status, setStatus] = useState<'pending' | 'unavailable' | undefined>(undefined);
    const filename = photo?.filename;
    const fallbackUrl = photo?.thumbnailUrl;
    // The object URL on screen. Switching full resolution on or off for the same
    // photo keeps it up until the other tier arrives, instead of blanking the
    // stage to a spinner for the whole download; it is revoked once replaced.
    const shownRef = useRef<{ filename: string; url: string; cached?: boolean } | null>(null);
    const release = () => {
        // A preview from the prefetch cache belongs to the cache.
        if (shownRef.current && !shownRef.current.cached) URL.revokeObjectURL(shownRef.current.url);
        shownRef.current = null;
    };
    useEffect(() => release, []);

    useEffect(() => {
        if (!filename) {
            release();
            setUrl(undefined);
            setLoading(false);
            setProgress(0);
            setStatus(undefined);
            return;
        }
        let active = true;
        let retryTimer: ReturnType<typeof setTimeout> | undefined;
        // A preview prefetched while the photo before it was on screen: show it now, no fetch.
        const adopt = (hit: string) => {
            if (shownRef.current?.url !== hit) release();
            shownRef.current = { filename, url: hit, cached: true };
            setProgress(100);
            setStatus(undefined);
            setUrl(hit);
            setLoading(false);
        };
        const cachedNow = fullRes ? undefined : getCachedPreview(filename);
        if (cachedNow) {
            adopt(cachedNow);
            return;
        }
        if (shownRef.current?.filename !== filename) {
            release();
            setUrl(undefined);
        }
        setProgress(0);
        setStatus(undefined);
        setLoading(fullRes);
        const controller = new AbortController();
        // 'image' is a SAS URL to the original blob -- for RAW files
        // (CR3/NEF/ARW/DNG/.../SRW) that's the undecoded raw file itself,
        // which no browser can render as an <img>, REGARDLESS of fullRes: a
        // fetch of it still succeeds (200, bytes arrive) and createObjectURL
        // happily wraps raw sensor bytes into a blob: URL, so without this
        // exclusion a RAW photo whose preview isn't generated yet would
        // "succeed" into an undecodable blob instead of falling through to
        // thumbnail or retrying -- confirmed live via a Network-panel trace
        // (Samsung__NX300__nx300.SRW: blob: URL created, never rendered).
        const order: Array<'preview' | 'image' | 'thumbnail'> = isRawFilename(filename)
            ? ['preview', 'thumbnail']
            : fullRes
                ? ['image', 'preview', 'thumbnail']
                : ['preview', 'image', 'thumbnail'];

        const attempt = async (retryIndex: number) => {
            try {
                // FR on a RAW: the backend's native-size embedded preview (the original itself can't be drawn).
                // A RAW with none (404) or a failed extraction just keeps the standard preview below.
                let blobUrl = '';
                if (!fullRes && previewInflight.has(filename)) {
                    await previewInflight.get(filename);
                    const hit = getCachedPreview(filename);
                    if (hit) {
                        if (active) adopt(hit);
                        return;
                    }
                }
                if (fullRes && isRawFilename(filename)) {
                    try {
                        blobUrl = await fetchProtectedBlobUrlWithProgress(`/api/photos/raw-full-preview/${encodeURIComponent(filename)}`, {
                            signal: controller.signal,
                            onProgress: (loadedBytes, totalBytes) => {
                                if (active) setProgress(totalBytes > 0 ? Math.min(99, Math.round((loadedBytes / totalBytes) * 100)) : 0);
                            },
                        });
                    } catch {
                        blobUrl = '';
                    }
                }
                if (!blobUrl) blobUrl = await fetchFirstAvailableTier(order, filename, fallbackUrl, fullRes, controller.signal, (loadedBytes, totalBytes) => {
                    if (active) {
                        setProgress(totalBytes > 0 ? Math.min(99, Math.round((loadedBytes / totalBytes) * 100)) : 0);
                    }
                });
                if (!active) {
                    if (blobUrl) URL.revokeObjectURL(blobUrl);
                    return;
                }
                if (!blobUrl) {
                    // Every tier 404'd -- nothing generated yet. Retry with backoff
                    // (loading/FR ring stays on through retries, see below).
                    if (retryIndex < PENDING_RETRY_DELAYS_MS.length) {
                        setStatus('pending');
                        retryTimer = setTimeout(() => { void attempt(retryIndex + 1); }, PENDING_RETRY_DELAYS_MS[retryIndex]);
                        return;
                    }
                    setStatus('unavailable');
                    setLoading(false);
                    return;
                }
                release();
                shownRef.current = { filename, url: blobUrl };
                setProgress(100);
                setStatus(undefined);
                setUrl(blobUrl);
                setLoading(false);
            } catch {
                if (!active) return;
                setLoading(false);
                // A failed switch of tier leaves the photo that is already showing.
                if (shownRef.current?.filename === filename) return;
                setUrl(undefined);
                setStatus('unavailable');
            }
        };

        void attempt(0);

        return () => {
            active = false;
            controller.abort();
            if (retryTimer) {
                clearTimeout(retryTimer);
            }
        };
    }, [filename, fullRes]); // eslint-disable-line react-hooks/exhaustive-deps

    // On the render that moves to a prefetched photo the state still holds the previous photo's picture.
    const cached = !fullRes && filename ? getCachedPreview(filename) : undefined;
    // Otherwise the previous picture must not pass for the new item's: the viewer would count it as
    // loaded, drop the dragged-in thumbnail and flash the old photo (seen swiping from a photo to a video).
    const own = filename && shownRef.current?.filename === filename ? url : undefined;
    return { url: cached ?? own, loading, progress, status };
}

export interface VideoSourceState {
    /** Streamable URL of the original; the browser range-reads it, nothing is downloaded up front. */
    src: string | undefined;
    /** Direct thumbnail URL for the player's poster (no fetch, no blob URL). */
    poster: string | undefined;
    /** True once the original can't be played (unsupported codec/container, or the URL stays rejected). */
    failed: boolean;
    /** Call from the <video> onError. */
    reportError: () => void;
}

/** Direct URL of a video's original for a <video> element. */
export function useVideoSource(photo?: Photo | null): VideoSourceState {
    const [src, setSrc] = useState<string | undefined>(undefined);
    const [poster, setPoster] = useState<string | undefined>(undefined);
    const [failed, setFailed] = useState(false);
    const retriedRef = useRef(false);
    const filename = photo && isVideoFilename(photo.filename) ? photo.filename : undefined;
    // Which video the state above belongs to; on the render that moves to another one it is still the last.
    const [ownedBy, setOwnedBy] = useState<string | undefined>(undefined);

    useEffect(() => {
        setOwnedBy(filename);
        retriedRef.current = false;
        setSrc(undefined);
        setPoster(undefined);
        setFailed(false);
        if (!filename) return;
        let active = true;
        void accessUrl('thumbnail', filename).then((url) => { if (active) setPoster(url || undefined); }).catch(() => {});
        void accessUrl('image', filename).then((url) => { if (active) setSrc(url || undefined); }).catch(() => {});
        return () => { active = false; };
    }, [filename]);

    // A <video> error carries no HTTP status, so probe the URL: a rejected token (401/403) is
    // worth one refresh; anything else (an undecodable codec such as ProRes or MXF) is final.
    const reportError = () => {
        if (!filename || !src) return;
        const current = src;
        void (async () => {
            try {
                const probe = await fetch(current, { headers: { Range: 'bytes=0-0' } });
                if ((probe.status === 401 || probe.status === 403) && !retriedRef.current) {
                    retriedRef.current = true;
                    await getMediaToken(true);
                    const refreshed = await accessUrl('image', filename);
                    if (refreshed && refreshed !== current) {
                        setSrc(refreshed);
                        return;
                    }
                }
            } catch {
                // fall through to failed
            }
            setFailed(true);
        })();
    };

    const own = ownedBy === filename;
    return { src: own ? src : undefined, poster: own ? poster : undefined, failed: own && failed, reportError };
}

/** Direct URL of a Live Photo's motion clip (see Photo.liveClip), resolved once the photo is shown. */
export function useLiveClipSource(clip?: string): string | undefined {
    const [src, setSrc] = useState<string | undefined>(undefined);
    useEffect(() => {
        setSrc(undefined);
        if (!clip) return;
        let active = true;
        void accessUrl('image', clip).then((url) => { if (active) setSrc(url || undefined); }).catch(() => {});
        return () => { active = false; };
    }, [clip]);
    return src;
}

// Shape of GET /api/photos/<filename>/metadata, trimmed to the fields the
// viewer's info panel renders.
export interface PhotoMetadata {
    exifSummary?: {
        camera?: string; lens?: string; fNumber?: string; exposureTime?: string;
        iso?: string; focalLength?: string; capturedAt?: string;
    };
    resolution?: { width?: number; height?: number };
    /** Bytes of the original. */
    size?: number;
    location?: { city?: string; country?: string; address?: string; latitude?: string; longitude?: string };
    tags?: string[];
    objects?: string[];
    ocrText?: string;
    caption?: string;
    uploadDate?: string;
}

/** Fetches the full metadata record for a single photo (info panel only). */
export async function fetchPhotoMetadata(filename: string): Promise<PhotoMetadata | null> {
    try {
        return await get<PhotoMetadata>(`/api/photos/${encodeURIComponent(filename)}/metadata`);
    } catch {
        return null;
    }
}

/** Persists a new rotation (normalized to 0/90/180/270) for a photo. */
export async function setPhotoRotation(filename: string, rotation: number): Promise<void> {
    const normalized = ((rotation % 360) + 360) % 360;
    await post(`/api/photos/${encodeURIComponent(filename)}/rotation`, { rotation: normalized });
}

// Resolves a photo's best downloadable media (full-size original, else
// preview, else thumbnail) directly to a fetched object URL -- same 404-
// tolerant per-tier fallback as the viewer (see fetchFirstAvailableTier), so
// a photo whose preview isn't generated yet still downloads its thumbnail
// instead of failing outright.
const fetchDownloadBlobUrl = (photo: Photo): Promise<string> => (
    fetchFirstAvailableTier(['image', 'preview', 'thumbnail'], photo.filename, photo.thumbnailUrl, false, new AbortController().signal, () => {})
);

const saveFromUrl = (href: string, filename: string, revokeAfterMs?: number) => {
    const anchor = document.createElement('a');
    anchor.href = href;
    anchor.download = filename;
    anchor.rel = 'noreferrer';
    anchor.style.display = 'none';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    if (revokeAfterMs !== undefined) setTimeout(() => URL.revokeObjectURL(href), revokeAfterMs);
};

// A signed storage URL whose response says 'attachment' with the original
// filename, so the browser streams the file to disk itself -- no buffering of
// the whole original in page memory first. '' when unavailable (proxy mode,
// not signed in yet), and the caller falls back to fetching the bytes.
const resolveDirectDownloadUrl = async (filename: string): Promise<string> => {
    try {
        const response = await get<{ url?: string }>(`/api/photos/access/image/${encodeURIComponent(filename)}?download=1`);
        return isHttpUrl(response?.url) ? String(response.url) : '';
    } catch {
        return '';
    }
};

/** Downloads a photo's file to the user's device. Resolves once the browser has been handed the file; throws on failure. */
export async function downloadPhoto(photo: Photo): Promise<void> {
    const direct = await resolveDirectDownloadUrl(photo.filename);
    if (direct) {
        saveFromUrl(direct, photo.filename);
        return;
    }
    // Fallback: best available tier fetched as a blob (preview/thumbnail when the original is missing).
    const objectUrl = await fetchDownloadBlobUrl(photo);
    if (!objectUrl) {
        throw new Error('No downloadable media for this photo.');
    }
    saveFromUrl(objectUrl, photo.filename, 5000);
}

/** Downloads a Live Photo as one zip holding the still and its motion clip under matching names. */
export async function downloadLivePhoto(photo: Photo): Promise<void> {
    const objectUrl = await fetchProtectedBlobUrl(`/api/photos/live-download/${encodeURIComponent(photo.filename)}`);
    const stem = photo.filename.includes('.') ? photo.filename.slice(0, photo.filename.lastIndexOf('.')) : photo.filename;
    saveFromUrl(objectUrl, `${stem}.zip`, 5000);
}
