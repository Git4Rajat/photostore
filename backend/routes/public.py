"""Blueprint: public routes, extracted from app.py.

Auto-extracted 2026-09-15 as part of the backend modularity pass -- shared
helpers/caches/table clients stay in app.py (imported as `app` and referenced
as app.<name> throughout, matching the exact late-binding lookup semantics
the code relied on when these functions lived in app.py directly, so
test-time monkeypatching of app.<name> globals still works unchanged).
"""
import threading
import time
from collections import OrderedDict

from flask import Blueprint

import app

public_bp = Blueprint('public', __name__)

# share-preview is unauthenticated and downloads + re-encodes a full original, so
# bound the work: a small TTL cache of finished previews (crawlers re-fetch the
# same image repeatedly) and a cap on conversions running at once.
_SHARE_PREVIEW_CACHE_MAX_BYTES = 32 * 1024 * 1024
_SHARE_PREVIEW_CACHE_TTL_SECONDS = 600
_SHARE_PREVIEW_MAX_CONCURRENT = 2
_share_preview_cache = OrderedDict()
_share_preview_cache_bytes = 0
_share_preview_cache_lock = threading.Lock()
_share_preview_slots = threading.BoundedSemaphore(_SHARE_PREVIEW_MAX_CONCURRENT)


def _share_preview_cache_get(key):
    with _share_preview_cache_lock:
        item = _share_preview_cache.get(key)
        if item is None:
            return None
        stored_at, data = item
        if time.monotonic() - stored_at > _SHARE_PREVIEW_CACHE_TTL_SECONDS:
            _share_preview_evict(key)
            return None
        _share_preview_cache.move_to_end(key)
        return data


def _share_preview_evict(key):
    global _share_preview_cache_bytes
    item = _share_preview_cache.pop(key, None)
    if item is not None:
        _share_preview_cache_bytes -= len(item[1])


def _share_preview_cache_put(key, data):
    global _share_preview_cache_bytes
    if len(data) > _SHARE_PREVIEW_CACHE_MAX_BYTES // 4:
        return
    with _share_preview_cache_lock:
        _share_preview_evict(key)
        _share_preview_cache[key] = (time.monotonic(), data)
        _share_preview_cache_bytes += len(data)
        while _share_preview_cache_bytes > _SHARE_PREVIEW_CACHE_MAX_BYTES and _share_preview_cache:
            _share_preview_evict(next(iter(_share_preview_cache)))

# "Someone opened your shared album" (the owner's bell, via /api/activity): the album
# row carries when its link was last opened and how many visits that makes. Visitors
# are anonymous, so one visit is any opens of one album within OPEN_WINDOW_SECONDS
# (paging, the snapshot handing over to the full app, a reload); that also bounds
# the writes an unauthenticated link can cause to one per album per window.
OPEN_WINDOW_SECONDS = 15 * 60
_recent_opens = OrderedDict()
_recent_opens_lock = threading.Lock()


def _record_album_open(entity) -> None:
    if app.albums_table_client is None or not entity:
        return
    key = (str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or ''))
    now = time.time()
    with _recent_opens_lock:
        if now - _recent_opens.get(key, 0) < OPEN_WINDOW_SECONDS:
            return
        _recent_opens[key] = now
        _recent_opens.move_to_end(key)
        while len(_recent_opens) > 2000:
            _recent_opens.popitem(last=False)
    try:
        if now - float(entity.get('lastOpenedAt') or 0) < OPEN_WINDOW_SECONDS:
            return  # Another replica already counted this visit.
        app.albums_table_client.update_entity(
            {'PartitionKey': key[0], 'RowKey': key[1], 'lastOpenedAt': now,
             'openCount': int(entity.get('openCount') or 0) + 1},
            mode=app.UpdateMode.MERGE)
    except Exception:
        app.app.logger.warning('Could not record a shared album open', exc_info=True)


@public_bp.route('/api/public/albums/<token>/opened', methods=['POST'])
def public_album_opened(token: str):
    """Beacon from the static snapshot page, which shows the album without calling the API.
    Always 204, so it says nothing about which tokens exist."""
    entity = app._find_public_album_by_token(token)
    if (entity and app._coerce_bool(entity.get('isPublic', False)) and not app._album_is_expired(entity)
            and not app._album_access_code(entity)):
        _record_album_open(entity)
    return '', 204


@public_bp.route('/public/album/<token>', methods=['GET'])
def public_album_share_page(token: str):
    """Crawler-facing share page for a public album.

    This is the URL users actually copy/share (see `_album_entity_to_payload`).
    It lives on the backend (not the SPA's own /public/album/<token> route)
    because the SPA is a static single-page app -- every route serves the same
    static index.html with fixed OG tags, so link-preview bots (iMessage,
    WhatsApp, Slack) never see a given album's real name/photo. This page
    returns real tags for the bot, then gives real browsers a tiny holding
    page that wakes the SPA before navigating to the interactive viewer.
    """
    entity = app._find_public_album_by_token(token)
    meta = app._public_album_share_meta(entity, token)
    spa_base = app._get_spa_base_url()
    redirect_url = f'{spa_base}/public/album/{app._urlquote(str(token))}'
    resp = app.make_response(app._render_public_album_share_page(meta, redirect_url))
    resp.headers['Content-Type'] = 'text/html; charset=utf-8'
    resp.headers['Cache-Control'] = 'no-store'
    # The page's own inline <style>/<script> (holding-page spinner + the health-
    # check fetch that wakes the SPA before redirecting) need a looser policy
    # than the app-wide default -- see _apply_security_headers in app.py, which
    # leaves this alone (setdefault) because it's set here first.
    resp.headers['Content-Security-Policy'] = (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        f"connect-src {spa_base}; frame-ancestors 'none'"
    )
    return resp

@public_bp.route('/public/albums/<token>', methods=['GET'])
@public_bp.route('/public/albums/<token>', methods=['POST'])
@public_bp.route('/api/public/albums/<token>', methods=['GET'])
@public_bp.route('/api/public/albums/<token>', methods=['POST'])
def public_album(token: str):
    data = app.request.get_json(silent=True) or {} if app.request.method == 'POST' else {}
    entity = app._find_public_album_by_token(token)
    if not entity:
        return app.jsonify({'error': 'Album not found'}), 404
    if not app._coerce_bool(entity.get('isPublic', False)):
        return app.jsonify({'error': 'Album not public'}), 404
    if app._album_is_expired(entity):
        return app.jsonify({'error': 'Album expired'}), 404

    access_code = app._album_access_code(entity)
    provided = ''
    if app.request.method == 'POST':
        provided = (data.get('accessCode') or '').strip()

    gate = app._album_access_code_gate(entity, token, provided)
    if gate is not None:
        return gate

    try:
        raw_offset = data.get('offset') if app.request.method == 'POST' else app.request.args.get('offset', 0)
        raw_limit = data.get('limit') if app.request.method == 'POST' else app.request.args.get('limit', 120)
        offset = max(0, int(raw_offset or 0))
        limit = max(1, min(240, int(raw_limit or 120)))
    except (TypeError, ValueError):
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400

    if offset == 0:
        _record_album_open(entity)
    filenames, total = app.album_store.page(entity, offset, limit)
    owner_id = str(entity.get('PartitionKey') or '')
    metadata_by_name = app._get_metadata_entities(owner_id, filenames) if owner_id and filenames else {}
    photos = []
    for name in filenames:
        metadata = metadata_by_name.get(name) if owner_id else {}
        if (metadata or {}).get('processing_state') == 'deleted':
            continue
        physical = app._blob_name_from_metadata(metadata, name)
        try:
            thumbnail_blob = app._derivative_blob_from_metadata(metadata, name, 'thumbnail', physical=physical)
        except ValueError:
            thumbnail_blob = None  # invalid receipt: the proxy route reports/handles it
        urls = app._public_photo_urls(token, name, blob_name=physical, thumbnail_blob=thumbnail_blob,
                                      grid_blob=app.grid_images.served_blob(metadata))
        photos.append({
            'filename': name,
            'url': urls['url'],
            'thumbnailUrl': urls['thumbnailUrl'],
            **({'gridUrl': urls['gridUrl']} if urls.get('gridUrl') else {}),
            'previewUrl': urls.get('previewUrl') or '',
            'rawFullPreviewUrl': urls.get('rawFullPreviewUrl') or '',
            'rotation': app._normalize_rotation((metadata or {}).get('rotation', 0)),
            'thumbnailRotation': app._thumbnail_rotation_from_metadata(metadata),
        })

    resp = app.make_response(app.jsonify({
        'album': {
            'name': entity.get('name', ''),
            'photoCount': total,
            # When the link stops working, so the page can say so up front ('' = never).
            'expiresAt': entity.get('publicExpiresAt') or '',
        },
        'photos': photos,
        'total': total,
        'offset': offset,
        'hasMore': offset + limit < total,
    }))
    # Issue a signed grant so the browser can subsequently load the (code-protected)
    # media, which are fetched as <img src> and cannot carry the access code themselves.
    if access_code:
        is_secure = app.request.is_secure
        resp.set_cookie(
            app._album_grant_cookie_name(token),
            app._sign_album_grant(token, access_code),
            httponly=True,
            secure=is_secure,
            # The SPA and this API live on different origins in every real
            # deployment, and the media routes below are loaded as <img src>
            # -- a cross-site subresource request. SameSite=Lax withholds the
            # cookie on those (browsers only send Lax cookies for same-site or
            # top-level navigations), so every preview/image/thumbnail proxy
            # request 404'd on _album_grant_valid and the lightbox silently
            # fell back to the thumbnail for every photo. SameSite=None (only
            # honored by browsers when Secure) restores cross-site delivery;
            # local plain-HTTP dev (frontend+backend both on localhost, so
            # same-site anyway) falls back to Lax since None without Secure is
            # rejected outright rather than silently downgraded.
            samesite='None' if is_secure else 'Lax',
            max_age=60 * 60 * 6,
            path='/',
        )
    return resp

@public_bp.route('/public/photos/<token>/thumbnail/<path:filename>', methods=['GET'])
def public_thumbnail(token: str, filename: str):
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    if not app._album_grant_valid(entity, token):
        return app.jsonify({'error': 'Not found'}), 404
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    if not app.album_store.contains(entity, safe_name):
        return app.jsonify({'error': 'Not found'}), 404

    if not app.blob_service_client:
        return app.jsonify({'error': 'Thumbnail service not configured'}), 503

    # Resolve the physical blob (anonymous UUID for anonymized photos) for the
    # album owner. The thumbnail blob shares the image's anonymous id.
    owner_id = str(entity.get('PartitionKey') or '')
    blob_name_to_serve = app.resolve_physical_blob_name(owner_id, safe_name, 'image') if owner_id else safe_name
    metadata = app._get_metadata_entity(owner_id, safe_name) if owner_id else None
    if metadata:
        blob_name_to_serve = app._derivative_blob_from_metadata(metadata, safe_name, 'thumbnail', physical=blob_name_to_serve)

    try:
        props = app.get_media_properties('thumbnail', blob_name_to_serve)
        content_type = props.get('content_type') or 'image/jpeg'
        return app._stream_media_response(
            'thumbnail',
            blob_name_to_serve,
            content_type=content_type,
            cache_control=app._album_media_cache_control(entity, 3600),
            content_length=props.get('size'),
        )
    except Exception as exc:
        if app._is_missing_media_error(exc):
            resp = app.Response(app.placeholder_bytes, mimetype='image/jpeg')
            resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            return resp
        print(f"Unexpected error serving public thumbnail for {safe_name}: {str(exc)}", flush=True)
        return app.jsonify({'error': 'Thumbnail not found'}), 404

@public_bp.route('/public/photos/<token>/grid/<path:filename>', methods=['GET'])
def public_grid_image(token: str, filename: str):
    """The sharp grid-tile image (grid_images.py), when signing a direct storage
    URL isn't possible. Same album, expiry and access-code checks as the
    thumbnail. A photo without one 404s rather than getting a placeholder: the
    page's srcset only lists it when the album payload carried a gridUrl."""
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    if not app._album_grant_valid(entity, token):
        return app.jsonify({'error': 'Not found'}), 404
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    if not app.album_store.contains(entity, safe_name):
        return app.jsonify({'error': 'Not found'}), 404
    owner_id = str(entity.get('PartitionKey') or '')
    metadata = app._get_metadata_entity(owner_id, safe_name) if owner_id else None
    blob = app.grid_images.served_blob(metadata)
    if not blob or not app.blob_service_client:
        return app.jsonify({'error': 'Not found'}), 404
    try:
        props = app.get_media_properties('thumbnail', blob)
        return app._stream_media_response(
            'thumbnail', blob, content_type=props.get('content_type') or app.GRID_CONTENT_TYPE,
            cache_control=app._album_media_cache_control(entity, 3600), content_length=props.get('size'),
        )
    except Exception as exc:
        if not app._is_missing_media_error(exc):
            app.app.logger.warning('Public grid image failed for %s: %s', safe_name, exc)
        return app.jsonify({'error': 'Not found'}), 404


@public_bp.route('/public/photos/<token>/image/<path:filename>', methods=['GET'])
def public_image(token: str, filename: str):
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    if not app._album_grant_valid(entity, token):
        return app.jsonify({'error': 'Not found'}), 404
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    if not app.album_store.contains(entity, safe_name):
        return app.jsonify({'error': 'Not found'}), 404

    owner_id = str(entity.get('PartitionKey') or '')
    blob_name_to_serve = app.resolve_physical_blob_name(owner_id, safe_name, 'image') if owner_id else safe_name

    try:
        try:
            props = app.get_media_properties('image', blob_name_to_serve)
            content_type = app._media_content_type(props.get('content_type'), safe_name)
            content_length = props.get('size')
        except Exception:
            content_type = 'image/jpeg'
            content_length = None
        return app._stream_media_response(
            'image',
            blob_name_to_serve,
            content_type=content_type,
            cache_control=app._album_media_cache_control(entity, 3600),
            content_length=content_length,
            download_filename=safe_name,
        )
    except Exception as exc:
        if app._is_missing_media_error(exc):
            return app.jsonify({'error': 'File not found in storage'}), 404
        app.app.logger.exception('Failed to serve public image for %s', safe_name)
        return app.jsonify({'error': 'Failed to retrieve image'}), 500

@public_bp.route('/public/photos/<token>/share-preview/<path:filename>', methods=['GET'])
def public_photo_share_preview(token: str, filename: str):
    """A properly link-preview-sized JPEG for a public album's OG image.

    The original photo (used directly for `url`) can be many MB at full
    sensor resolution -- too large for WhatsApp/Facebook/Slack/Twitter's
    crawler size caps (5-8MB) -- while the 120x120 gallery thumbnail is below
    their ~200x200 minimum and gets silently dropped instead. This reuses
    `convert_image_to_jpeg` (already used by the RAW/HEIC preview route
    above), which bounds to 2048px / ~1MB via `_encode_preview_jpeg` --
    comfortably inside every major platform's limits.
    """
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    if not app._album_grant_valid(entity, token):
        return app.jsonify({'error': 'Not found'}), 404
    safe_name = app._validate_media_filename(filename)
    if not safe_name or not app.album_store.contains(entity, safe_name):
        return app.jsonify({'error': 'Not found'}), 404
    try:
        owner_id = str(entity.get('PartitionKey') or '')
        blob_name = app.resolve_physical_blob_name(owner_id, safe_name, 'image') if owner_id else safe_name
        cache_key = (owner_id, blob_name)
        preview_bytes = _share_preview_cache_get(cache_key)
        if preview_bytes is None:
            if not _share_preview_slots.acquire(blocking=False):
                resp = app.jsonify({'error': 'Preview is busy, retry shortly'})
                resp.headers['Retry-After'] = '5'
                return resp, 503
            try:
                image_bytes = app.download_media_bytes('image', blob_name)
                preview_bytes = app.convert_image_to_jpeg(image_bytes, safe_name)
            finally:
                _share_preview_slots.release()
            _share_preview_cache_put(cache_key, preview_bytes)
        resp = app.Response(preview_bytes, mimetype='image/jpeg')
        resp.headers['Cache-Control'] = app._album_media_cache_control(entity, 86400)
        return resp
    except Exception as exc:
        if app._is_missing_media_error(exc):
            return app.jsonify({'error': 'File not found in storage'}), 404
        app.app.logger.exception('Failed to build public share-preview image for %s', safe_name)
        return app.jsonify({'error': 'Failed to build preview'}), 503

@public_bp.route('/public/photos/<token>/preview/<path:filename>', methods=['GET'])
def public_preview(token: str, filename: str):
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    if not app._album_grant_valid(entity, token):
        return app.jsonify({'error': 'Not found'}), 404
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    if not app.album_store.contains(entity, safe_name):
        return app.jsonify({'error': 'Not found'}), 404

    if app._filename_requires_backend_preview(safe_name):
        owner_id = str(entity.get('PartitionKey') or '')
        cached_blob_name = app.resolve_physical_blob_name(owner_id, safe_name, 'image') if owner_id else safe_name
        try:
            cached = app._stream_cached_preview(safe_name, cache_control=app._album_media_cache_control(entity, 3600), blob_name=cached_blob_name,
                                                metadata=app._get_metadata_entity(owner_id, safe_name))
        except Exception:
            app.app.logger.exception('Failed to stream cached public preview for %s', safe_name)
            cached = None
        if cached is not None:
            return cached
        queued = app._enqueue_preview_generation_job(owner_id, safe_name) if owner_id else {'status': 'failed'}
        if queued.get('status') in {'queued', 'already_queued'}:
            return app.jsonify({
                'error': 'Preview is being prepared',
                'reason': 'preview_queued',
                'detail': 'The server queued a background preview build for this file. Try again shortly.',
            }), 503
        return app.jsonify({
            'error': 'Preview not available yet',
            'reason': 'preview_unavailable',
            'detail': 'Preview generation is unavailable right now. Please try again later.',
        }), 503

    try:
        owner_id = str(entity.get('PartitionKey') or '')
        blob_name_to_read = app.resolve_physical_blob_name(owner_id, safe_name, 'image') if owner_id else safe_name
        image_bytes = app.download_media_bytes('image', blob_name_to_read)
        preview_bytes = app.convert_image_to_jpeg(image_bytes, safe_name)
        if not preview_bytes or (app._filename_requires_backend_preview(safe_name) and not app._looks_like_jpeg(preview_bytes)):
            return app.jsonify(app._preview_failure_payload(safe_name)), 422
        resp = app.Response(preview_bytes, mimetype='image/jpeg')
        resp.headers['Cache-Control'] = app._album_media_cache_control(entity, 3600)
        return resp
    except Exception as exc:
        if app._is_missing_media_error(exc):
            return app.jsonify({'error': 'File not found in storage', 'reason': 'missing'}), 404
        app.app.logger.exception('Failed to create public preview for %s', safe_name)
        return app.jsonify({
            'error': 'Failed to create preview',
            'reason': 'server_error',
            'detail': 'The server hit an error while building this preview.',
        }), 503

@public_bp.route('/public/photos/<token>/raw-full-preview/<path:filename>', methods=['GET'])
def public_raw_full_preview(token: str, filename: str):
    """Public-album equivalent of proxy_raw_full_preview (routes/photos.py)
    for the lightbox's FR ("full resolution") button on RAW photos. Without
    this, the FR button always called the authenticated-only backend route,
    which 401s for anonymous album visitors. Never falls back to a full
    demosaic, same reasoning as the authenticated route.
    """
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    if not app._album_grant_valid(entity, token):
        return app.jsonify({'error': 'Not found'}), 404
    safe_name = app._validate_media_filename(filename)
    if not safe_name or not app.album_store.contains(entity, safe_name):
        return app.jsonify({'error': 'Not found'}), 404

    ext = safe_name.rsplit('.', 1)[-1].lower() if '.' in safe_name else ''
    if ext not in app.RAW_EXTENSIONS_RAWPY and ext not in app.RAW_EXTENSIONS_CINEMA:
        return app.jsonify({'error': 'Not a RAW file'}), 400

    try:
        owner_id = str(entity.get('PartitionKey') or '')
        blob_name_to_read = app.resolve_physical_blob_name(owner_id, safe_name, 'image') if owner_id else safe_name
        image_bytes = app.download_media_bytes('image', blob_name_to_read)
    except Exception as exc:
        if app._is_missing_media_error(exc):
            return app.jsonify({'error': 'File not found in storage'}), 404
        app.app.logger.exception('Failed to read public RAW original for %s', safe_name)
        return app.jsonify({'error': 'Failed to retrieve image'}), 503

    preview_bytes = app.extract_raw_native_preview_bytes(image_bytes, safe_name)
    if not preview_bytes:
        return app.jsonify({
            'error': 'No native preview available',
            'reason': 'raw_native_preview_unavailable',
            'detail': 'No higher-resolution preview is available for this RAW file — showing the standard preview.',
        }), 404

    resp = app.Response(preview_bytes, mimetype='image/jpeg')
    resp.headers['Cache-Control'] = app._album_media_cache_control(entity, 3600)
    return resp

# Photos read ahead while the previous one is being zipped; bounds memory to roughly this many originals.
_ZIP_READ_AHEAD = 4


class _ZipSink:
    """Write-only, non-seekable target so ZipFile streams (data descriptors) instead of seeking back."""

    def __init__(self) -> None:
        self._chunks: list = []
        self._pos = 0

    def write(self, data) -> int:
        self._chunks.append(bytes(data))
        self._pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self._pos

    def flush(self) -> None:
        return None

    def drain(self) -> bytes:
        out = b''.join(self._chunks)
        self._chunks.clear()
        return out


def _chain_first(first, rest):
    yield first
    yield from rest


def _prefetched_originals(names, read):
    """Yield (name, bytes) in order, reading a few photos ahead in threads; unreadable ones are skipped."""
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor

    pool = ThreadPoolExecutor(max_workers=_ZIP_READ_AHEAD, thread_name_prefix='album-zip')
    pending: deque = deque()
    queue = iter(names)
    try:
        def fill() -> None:
            while len(pending) < _ZIP_READ_AHEAD:
                name = next(queue, None)
                if name is None:
                    return
                pending.append((name, pool.submit(read, name)))

        fill()
        while pending:
            name, future = pending.popleft()
            fill()
            try:
                yield name, future.result()
            except Exception as exc:
                print(f"Skipping {name} while creating public album download: {str(exc)}", flush=True)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


@public_bp.route('/public/albums/<token>/download-check', methods=['GET'])
def public_album_download_check(token: str):
    """Cheap reachability/validity probe the frontend calls before submitting
    the real download form. The form POST (below) can't be driven through
    httpClient — a browser form submission gives no programmatic success/
    failure signal — so this lets a dead backend or an expired/removed album
    be caught and shown to the user instead of silently opening a blank tab.
    Deliberately does not re-validate the access code (the album page load
    already did, and the real download POST re-checks it via the grant
    cookie): this only needs to answer "is there something to download",
    which doesn't require credentialed cross-origin CORS.
    """
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404
    return app.jsonify({'ok': True})

@public_bp.route('/public/albums/<token>/download', methods=['GET', 'POST'])
def public_album_download(token: str):
    # GET is accepted as well as the form POST: a browser that blocks the download popup can
    # downgrade a targeted form submission to a plain navigation, which used to answer 405.
    entity = app._find_public_album_by_token(token)
    if not entity or not app._coerce_bool(entity.get('isPublic', False)) or app._album_is_expired(entity):
        return app.jsonify({'error': 'Not found'}), 404

    if app.request.method == 'GET':
        data = app.request.args.to_dict(flat=True)
    else:
        data = app.request.form.to_dict(flat=True) if app.request.form else (app.request.get_json(silent=True) or {})
    provided = (data.get('accessCode') or '').strip()
    gate = app._album_access_code_gate(entity, token, provided)
    if gate is not None:
        return gate

    raw_filenames = data.get('filenames', [])
    filenames: app.List[str]
    if isinstance(raw_filenames, str) and raw_filenames.strip():
        try:
            parsed = app.json.loads(raw_filenames)
            filenames = [str(item) for item in parsed if isinstance(item, (str, int, float))]
        except Exception:
            filenames = [item.strip() for item in raw_filenames.split(',') if item.strip()]
    elif isinstance(raw_filenames, list):
        filenames = [str(item) for item in raw_filenames]
    else:
        filenames = app._album_filenames(entity)

    album_filenames = set(app._album_filenames(entity))
    selected = [name for name in filenames if name in album_filenames]
    if not selected:
        selected = app._album_filenames(entity)

    # Stream the archive as it is built instead of spooling it to disk first: the first byte goes out
    # immediately (a big album can't hit the ingress request timeout or the replica's small scratch
    # disk) and photos are read a few at a time rather than one after another.
    owner_id = str(entity.get('PartitionKey') or '')

    def read_original(name: str) -> bytes:
        # Read from the physical (anonymous) blob, but keep the original filename as the entry name.
        blob_name = app.resolve_physical_blob_name(owner_id, name, 'image') if owner_id else name
        return app.download_media_bytes('image', blob_name)

    originals = _prefetched_originals(selected, read_original)
    first = next(originals, None)
    if first is None:
        originals.close()
        return app.jsonify({'error': 'No files could be downloaded'}), 404

    def _stream_zip():
        sink = _ZipSink()
        try:
            # Photos are already compressed, so store them: deflating only burns CPU.
            with app.zipfile.ZipFile(sink, 'w', compression=app.zipfile.ZIP_STORED) as zip_file:
                for name, data_bytes in _chain_first(first, originals):
                    zip_file.writestr(name, data_bytes)
                    yield sink.drain()
            yield sink.drain()
        finally:
            originals.close()

    resp = app.Response(app.stream_with_context(_stream_zip()), mimetype='application/zip')
    resp.headers['Content-Disposition'] = f'attachment; filename=public-album-{token}.zip'
    resp.headers['Cache-Control'] = 'no-store'
    # Proxies must not buffer the body, or the first byte is only sent once the whole zip is built.
    resp.headers['X-Accel-Buffering'] = 'no'
    return resp
