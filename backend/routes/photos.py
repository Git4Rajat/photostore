"""Blueprint: photos routes, extracted from app.py.

Auto-extracted 2026-09-15 as part of the backend modularity pass -- shared
helpers/caches/table clients stay in app.py (imported as `app` and referenced
as app.<name> throughout, matching the exact late-binding lookup semantics
the code relied on when these functions lived in app.py directly, so
test-time monkeypatching of app.<name> globals still works unchanged).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone

from flask import Blueprint

import json

import app
import ordering_utils
import search_db
import storage_utils

SORT_INDEX_CLIENT_MAX_ROWS = int(__import__('os').getenv('SORT_INDEX_CLIENT_MAX_ROWS', '200000'))

photos_bp = Blueprint('photos', __name__)

def _library_has_metadata_rows(user_id: str):
    """Return True/False when a cheap one-row metadata probe can tell whether
    this library has photos; None means "unknown, preserve the building path"."""
    if app.metadata_table_client is None:
        return None
    try:
        rows = app.metadata_table_client.query_entities(
            f"PartitionKey eq '{app._escape_odata(user_id)}'",
            select=['RowKey'],
            results_per_page=1,
        )
        page_iter = rows.by_page() if hasattr(rows, 'by_page') else iter([rows])
        for page in page_iter:
            return next(iter(page), None) is not None
        return False
    except Exception:
        app.app.logger.warning('Could not probe library emptiness for %s', user_id, exc_info=True)
        return None


@photos_bp.route('/api/photos/thumbnail/<path:filename>', methods=['GET'])
def proxy_thumbnail(filename: str):
    """Serve a thumbnail blob or a placeholder when the blob is missing."""
    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400

    metadata_entity = app._get_metadata_entity(user_id, safe_name)
    if not metadata_entity:
        return app.jsonify({'error': 'Not found'}), 404

    # Resolve the blob name: use anonymous ID if available, fallback to original filename
    physical = app._resolve_media_blob_name(user_id, safe_name, metadata_entity)
    blob_name_to_serve = app._derivative_blob_from_metadata(metadata_entity, safe_name, 'thumbnail', physical=physical)

    try:
        props = app.get_media_properties('thumbnail', blob_name_to_serve)
        content_type = props.get('content_type') or 'image/jpeg'
        return app._stream_media_response(
            'thumbnail',
            blob_name_to_serve,
            content_type=content_type,
            cache_control='private, max-age=3600',
            content_length=props.get('size'),
        )
    except Exception as e:
        if '404' in str(e) or 'ResourceNotFound' in str(e) or 'does not exist' in str(e).lower():
            if app._filename_requires_backend_preview(safe_name):
                return proxy_preview(safe_name)
            resp = app.Response(app.placeholder_bytes, mimetype='image/jpeg')
            resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            return resp
        print(f"Unexpected error serving thumbnail for {safe_name}: {str(e)}", flush=True)
        return app.jsonify({'error': 'Failed to access thumbnail'}), 503

@photos_bp.route('/api/photos/access/<kind>/<path:filename>', methods=['GET'])
def photo_access_url(kind: str, filename: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    metadata = app._get_metadata_entity(user_id, safe_name)
    if not metadata:
        return app.jsonify({'error': 'Not found'}), 404
    if not app._is_supported_photo_access_kind(kind):
        return app.jsonify({'error': 'Invalid media kind'}), 400
    if not app.blob_service_client or not app.account_name:
        return app.jsonify({'error': 'Media access is not configured'}), 503
    if kind == 'image' and app._library_is_suspended(user_id):
        # A stopped library is viewable at preview size only, and nothing downloads.
        if app.request.args.get('download') in ('1', 'true'):
            return app._library_suspended_response()
        kind = 'preview'
    if kind == 'preview':
        fallback = app._preview_access_response(safe_name, metadata)
        if fallback is not None:
            return app.jsonify(fallback)
    if kind == 'thumbnail':
        fallback = app._thumbnail_access_response(safe_name, metadata)
        if fallback is not None:
            return app.jsonify(fallback)
    container = app._photo_access_container(kind)
    if container is None:
        return app.jsonify({'error': 'Invalid media kind'}), 400
    try:
        blob_name = app._blob_name_from_metadata(metadata, safe_name)
        if kind in ('thumbnail', 'preview'):
            blob_name = app._derivative_blob_from_metadata(metadata, safe_name, kind)
        # ?download=1: an 'attachment' URL the browser saves straight from storage
        # (streamed natively, original filename) instead of the client buffering it.
        as_attachment = kind == 'image' and app.request.args.get('download') in ('1', 'true')
        url, expires_at = app._create_stable_read_sas_url(
            container,
            blob_name,
            download_filename=safe_name if kind == 'image' else None,
            content_type=app._forced_media_content_type(kind, safe_name),
            **({'attachment': True} if as_attachment else {}),
        )
        return app.jsonify(app._access_url_response(url, expires_at, safe_name, kind))
    except Exception as exc:
        app.app.logger.exception('Failed to mint %s access URL for %s', kind, safe_name)
        return app.jsonify({'error': f'Failed to create {kind} access URL'}), 503

@photos_bp.route('/api/photos/access-batch', methods=['POST'])
def photo_access_url_batch():
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    kind = str(data.get('kind') or 'thumbnail').strip().lower()
    filenames = data.get('filenames') or []
    if not app._is_supported_photo_access_kind(kind):
        return app.jsonify({'error': 'Invalid media kind'}), 400
    if not isinstance(filenames, list) or not filenames:
        return app.jsonify({'error': 'filenames must be a non-empty list'}), 400
    if len(filenames) > 2000:
        return app.jsonify({'error': 'Too many filenames'}), 400
    if not app.blob_service_client or not app.account_name:
        return app.jsonify({'error': 'Media access is not configured'}), 503
    requested_kind = kind
    if kind == 'image' and app._library_is_suspended(user_id):
        kind = 'preview'  # a stopped library is viewable at preview size only

    # Resolve filename -> {anonymousImageId, thumbnail_status, preview_status}
    # from the access index (see storage_utils.py's "Access index" section)
    # instead of one Table Storage get_entity round trip per filename. Unlike
    # the listing index /photos uses, this one deliberately INCLUDES trashed
    # rows, so the Recently Deleted page no longer guarantees a fallback miss
    # for every filename it requests -- that per-filename Table Storage
    # fallback (up to 200 sequential-ish round trips for one page) was slow
    # enough to tie up this backend's thin GUNICORN_THREADS pool long enough
    # to starve the liveness probe and crash-loop the whole replica (see
    # storage_utils.py's access-index module comment for the full incident).
    #
    # allow_sync_build=False: a cold account (index never built) must not
    # block this request on a full-library scan -- fall back to the
    # per-filename path below for this one call, same as /photos/timeline's
    # identical allow_sync_build=False use of the listing index.
    safe_names = []
    for raw_name in filenames:
        safe_name = app._validate_media_filename(str(raw_name or ''))
        if safe_name:
            safe_names.append(safe_name)

    # Only the requested names are read from a cached compact map -- never the
    # whole index copied per call (see storage_utils.lookup_access_entries).
    metadata_map: app.Dict[str, app.Dict] = {}
    try:
        found = app.lookup_access_entries(user_id, safe_names)
    except Exception:
        app.app.logger.exception('Access index lookup failed for %s', user_id)
        found = None
    if found is not None:
        metadata_map.update(found)
        try:
            if app.access_index_is_dirty(user_id):
                app._trigger_indexer_rebuild(user_id, reason='access-dirty', scope='light')  # sort/access only; never this process
        except Exception:
            pass
    else:
        # No access index yet: have the worker build it (sort/access only -- not the whole
        # library); this call uses the per-filename fallback below.
        try:
            app._trigger_indexer_rebuild(user_id, reason='no-access-index', scope='light')
        except Exception:
            pass

    # Remaining misses are now the rare case (a brand-new upload not yet
    # merged into the access index, or a genuinely cold/unbuilt index) rather
    # than the guaranteed case trashed filenames used to be. Same
    # bounded-concurrency per-filename fallback as before for whatever's
    # still missing.
    misses = [name for name in safe_names if name not in metadata_map]
    if misses:
        with ThreadPoolExecutor(max_workers=app.DELETE_IO_CONCURRENCY) as executor:
            fetched = executor.map(lambda name: (name, app._get_metadata_entity(user_id, name)), misses)
        for name, entity in fetched:
            if entity:
                metadata_map[name] = entity

    urls: app.Dict[str, str] = {}
    expires_at = ''
    for safe_name in safe_names:
        metadata = metadata_map.get(safe_name)
        if not metadata:
            continue
        container = app._photo_access_container(kind)
        if container is None:
            continue
        if kind == 'thumbnail':
            fallback = app._thumbnail_access_response(safe_name, metadata)
            if fallback is not None:
                urls[safe_name] = fallback['url']
                continue
        if kind == 'preview':
            fallback = app._preview_access_response(safe_name, metadata)
            if fallback is not None:
                urls[safe_name] = fallback['url']
                continue
        try:
            blob_name = app._blob_name_from_metadata(metadata, safe_name)
            if kind in ('thumbnail', 'preview'):
                blob_name = app._derivative_blob_from_metadata(metadata, safe_name, kind)
            url, expires_at = app._create_stable_read_sas_url(
                container,
                blob_name,
                download_filename=safe_name if kind == 'image' else None,
                content_type=app._forced_media_content_type(kind, safe_name),
            )
            urls[safe_name] = url
        except Exception:
            continue

    return app.jsonify({
        'kind': requested_kind,
        'expiresAt': expires_at,
        'urls': urls,
    })

@photos_bp.route('/api/photos/preview/<path:filename>', methods=['GET'])
def proxy_preview(filename: str):
    """Serve a browser-displayable preview for files that cannot be shown directly."""
    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400

    preview_metadata = app._get_metadata_entity(user_id, safe_name)
    if not preview_metadata:
        return app.jsonify({'error': 'Not found'}), 404
    preview_blob_name = app._blob_name_from_metadata(preview_metadata, safe_name)

    # Used to be gated to _filename_requires_backend_preview(safe_name) (RAW/
    # HEIC/JXL only, formats the browser can't render directly at all). Now
    # that the shrunk preview is the default lightbox image for every photo,
    # the cached-blob-or-enqueue-and-503 branch below needs to cover every
    # image file, not just the browser-unviewable ones -- otherwise an
    # ordinary JPEG falls into the synchronous, uncached convert-on-every-
    # request branch further down, which was only ever meant as a rare
    # defensive fallback, not a path fit to serve every photo view.
    # _filename_requires_backend_preview itself is left as-is: it still means
    # exactly what it says ("browser can't display the original directly")
    # and is used elsewhere for that narrower question.
    if not app.is_video_file(safe_name):
        try:
            cached = app._stream_cached_preview(safe_name, cache_control='private, max-age=3600', blob_name=preview_blob_name, metadata=preview_metadata)
        except Exception:
            app.app.logger.exception('Failed to stream cached preview for %s', safe_name)
            cached = None
        if cached is not None:
            return cached
        queued = app._enqueue_preview_generation_job(user_id, safe_name)
        if queued.get('status') in {'queued', 'already_queued'}:
            return app.jsonify({
                'error': 'Preview is being prepared',
                'reason': 'preview_queued',
                'detail': 'The server queued a background preview build for this file. Try again shortly.',
                'jobId': queued.get('jobId') or '',
                'canDownloadOriginal': True,
            }), 503
        if queued.get('status') == 'unavailable':
            return app.jsonify({
                'error': 'Preview worker unavailable',
                'reason': 'preview_worker_unavailable',
                'detail': 'Preview generation worker is unavailable. Please try again later.',
                'canDownloadOriginal': True,
            }), 503
        return app.jsonify({
            'error': 'Preview queue failed',
            'reason': 'preview_queue_failed',
            'detail': 'Could not queue preview generation. Please try again.',
            'canDownloadOriginal': True,
        }), 503

    try:
        return proxy_thumbnail(safe_name)
    except Exception as exc:
        if app._is_missing_media_error(exc):
            return app.jsonify({
                'error': 'File not found in storage',
                'reason': 'missing',
                'detail': 'The original file could not be found in storage.',
            }), 404
        app.app.logger.exception('Failed to create preview for %s', safe_name)
        return app.jsonify({
            'error': 'Failed to create preview',
            'reason': 'server_error',
            'detail': 'The server hit an error while building this preview. Please try again.',
            'canDownloadOriginal': True,
        }), 503

@photos_bp.route('/api/photos/image/<path:filename>', methods=['GET'])
def proxy_image(filename: str):
    """Serve full image bytes from storage via backend proxy."""
    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400

    metadata_entity = app._get_metadata_entity(user_id, safe_name)
    if not metadata_entity:
        return app.jsonify({'error': 'Not found'}), 404

    if not app.blob_service_client:
        return app.jsonify({'error': 'Image service not configured'}), 503

    # Resolve the blob name: use anonymous ID if available, fallback to original filename
    blob_name_to_serve = app._resolve_media_blob_name(user_id, safe_name, metadata_entity)

    try:
        try:
            props = app.get_media_properties('image', blob_name_to_serve)
            content_type = app._media_content_type(props.get('content_type'), safe_name)
        except Exception as e:
            # File doesn't exist or can't be accessed
            if '404' in str(e) or 'ResourceNotFound' in str(e) or 'does not exist' in str(e).lower():
                return app.jsonify({'error': 'File not found in storage'}), 404
            return app.jsonify({'error': 'Failed to access image metadata'}), 503

        return app._stream_media_response(
            'image',
            blob_name_to_serve,
            content_type=content_type,
            cache_control='private, max-age=3600',
            content_length=props.get('size'),
            download_filename=safe_name,
        )
    except Exception as e:
        # Check if it's a file not found error
        if '404' in str(e) or 'ResourceNotFound' in str(e) or 'does not exist' in str(e).lower():
            return app.jsonify({'error': 'File not found in storage'}), 404
        # Other errors
        print(f"Unexpected error serving image for {safe_name}: {str(e)}", flush=True)
        return app.jsonify({'error': 'Failed to retrieve image'}), 503

@photos_bp.route('/api/photos/live-download/<path:filename>', methods=['GET'])
def download_live_photo(filename: str):
    """A Live Photo as one zip: the still plus its motion clip under matching names. Same access rule as the
    plain original download (the caller's own library; blocked while the library is stopped)."""
    import io
    import zipfile
    import live_photos

    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    metadata_entity = app._get_metadata_entity(user_id, safe_name)
    if not metadata_entity:
        return app.jsonify({'error': 'Not found'}), 404
    clip_name = str(metadata_entity.get(live_photos.PHOTO_CLIP) or '')
    if not clip_name:
        return app.jsonify({'error': 'Not a Live Photo'}), 404
    clip_entity = app._get_metadata_entity(user_id, clip_name)
    if not clip_entity or not app.blob_service_client:
        return app.jsonify({'error': 'Live Photo clip not found'}), 404

    still_entry, clip_entry = live_photos.download_entry_names(safe_name, clip_name)
    try:
        buffer = io.BytesIO()
        # Stored, not deflated: both files are already compressed. A clip is a few MB, so building it in memory is fine.
        with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_STORED) as archive:
            archive.writestr(still_entry, app.download_media_bytes('image', app._resolve_media_blob_name(user_id, safe_name, metadata_entity)))
            archive.writestr(clip_entry, app.download_media_bytes('image', app._resolve_media_blob_name(user_id, clip_name, clip_entity)))
    except Exception as exc:
        if app._is_missing_media_error(exc):
            return app.jsonify({'error': 'File not found in storage'}), 404
        app.app.logger.exception('Failed to build Live Photo download for %s', safe_name)
        return app.jsonify({'error': 'Failed to retrieve Live Photo'}), 503
    resp = app.Response(buffer.getvalue(), mimetype='application/zip')
    stem = still_entry.rsplit('.', 1)[0]
    resp.headers['Content-Disposition'] = f"attachment; filename*=UTF-8''{app._urlquote(stem + '.zip')}"
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


@photos_bp.route('/api/photos/raw-full-preview/<path:filename>', methods=['GET'])
def proxy_raw_full_preview(filename: str):
    """Serve the largest embedded RAW preview at native size for the lightbox's
    FR ("full resolution") button.

    Deliberately never falls back to a full demosaic (rawpy.postprocess()) --
    that call has no timeout or resource guard anywhere in this codebase and is
    only safe today because it's confined to the async preview-generation
    worker job, not a synchronous web request. A RAW file with no embedded
    preview simply has no native preview available here.
    """
    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400

    ext = safe_name.rsplit('.', 1)[-1].lower() if '.' in safe_name else ''
    if ext not in app.RAW_EXTENSIONS_RAWPY and ext not in app.RAW_EXTENSIONS_CINEMA:
        return app.jsonify({'error': 'Not a RAW file'}), 400

    metadata_entity = app._get_metadata_entity(user_id, safe_name)
    if not metadata_entity:
        return app.jsonify({'error': 'Not found'}), 404

    if not app.blob_service_client:
        return app.jsonify({'error': 'Image service not configured'}), 503

    blob_name_to_serve = app._resolve_media_blob_name(user_id, safe_name, metadata_entity)

    try:
        image_bytes = app.download_media_bytes('image', blob_name_to_serve)
    except Exception as e:
        if '404' in str(e) or 'ResourceNotFound' in str(e) or 'does not exist' in str(e).lower():
            return app.jsonify({'error': 'File not found in storage'}), 404
        print(f"Unexpected error reading RAW original for {safe_name}: {str(e)}", flush=True)
        return app.jsonify({'error': 'Failed to retrieve image'}), 503

    preview_bytes = app.extract_raw_native_preview_bytes(image_bytes, safe_name)
    if not preview_bytes:
        return app.jsonify({
            'error': 'No native preview available',
            'reason': 'raw_native_preview_unavailable',
            'detail': 'No higher-resolution preview is available for this RAW file — showing the standard preview.',
        }), 404

    response = app.Response(preview_bytes, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'private, max-age=3600'
    return response

@photos_bp.route('/photos', methods=['GET'])
@photos_bp.route('/photos/', methods=['GET'])
@photos_bp.route('/api/photos', methods=['GET'])
@photos_bp.route('/api/photos/', methods=['GET'])
def list_photos():
    try:
        # Default to capture-date order so a request without an explicit sort opens
        # on the most recently taken photos (matches the gallery's default view).
        sort = app.request.args.get('sort', 'capture')
        offset = int(app.request.args.get('offset', '0'))
        limit = int(app.request.args.get('limit', '24'))
        rating = max(0, min(5, int(app.request.args.get('rating', 0))))
        min_rating = max(0, min(5, int(app.request.args.get('minRating', 0))))
        min_likes = max(0, int(app.request.args.get('minLikes', 0)))
    except ValueError:
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400

    app.g.direct_media = app.request.args.get('directMedia') in ('1', 'true')
    capture_start, capture_end = app._parse_capture_range_args()
    name_contains = (app.request.args.get('nameContains') or '').strip()
    person_id = (app.request.args.get('personId') or '').strip()
    ids_only = app.request.args.get('idsOnly') in ('1', 'true')
    media = (app.request.args.get('media') or '').strip().lower()
    # idsOnly returns just filenames (up to 5000 per call) -- how "select every match" walks a huge
    # result set without loading a photo record for each; otherwise a page stays a sensible size.
    limit = max(1, min(5000 if ids_only else 1000, limit))
    offset = max(0, offset)

    user_id, error = app._require_user_id()
    if error:
        return error
    # Ordering, date range and paging run as SQL over the library's local SQLite
    # database (flat memory); only the returned page is read fresh from the table.
    db = app._open_library_db(user_id)
    if db is None:
        if _library_has_metadata_rows(user_id) is False:
            return app.jsonify({'photos': [], 'total': 0})
        return app.jsonify({'photos': [], 'total': 0, 'indexBuilding': True})
    try:
        filenames, total = db.list_page(
            sort=sort, offset=offset, limit=limit,
            capture_start_day=app._day_ordinal(capture_start), capture_end_day=app._day_ordinal(capture_end),
            name_contains=name_contains, person_id=person_id, rating=rating, min_rating=min_rating, min_likes=min_likes,
            media=media,
        )
    except Exception as exc:
        app.app.logger.exception('Photo list query failed')
        search_db.report_failure(db, exc)
        return app.jsonify({'error': 'Unable to read photo metadata.', 'retryable': True}), 503
    if ids_only:
        return app.jsonify({'filenames': filenames, 'total': total, 'offset': offset, 'hasMore': offset + limit < total})

    fetched = _page_entities(db, user_id, filenames)
    metadata_map = {name: row for name, row in fetched.items() if row and row.get('processing_state') != 'deleted'}
    selected = [name for name in filenames if name in metadata_map]

    # Backfill: rows uploaded before finalize persisted uploadDate sort via the
    # volatile last_processing_update fallback. Stamp the derived value as their
    # permanent uploadDate (best-effort, capped per request, page rows only) so
    # their position can never shift again.
    backfilled = 0
    for name in selected:
        if backfilled >= app.UPLOAD_DATE_BACKFILL_MAX_PER_REQUEST:
            break
        row = metadata_map[name]
        if row.get('uploadDate'):
            continue
        derived = str(row.get('upload_started_at') or row.get('last_processing_update') or '')
        if not derived:
            continue
        try:
            app._update_metadata_entity_fields(user_id, name, {'uploadDate': derived})
            row['uploadDate'] = derived
            backfilled += 1
        except Exception:
            break  # storage hiccup: stop backfilling, listing still works

    # Persist blob size for legacy rows that predate finalize-time stamping, so the
    # gallery stops doing a blob HEAD per tile. Capped per request (converges over
    # a few page views).
    props_backfilled = 0
    for name in selected:
        if props_backfilled >= app.PHOTO_PROPS_BACKFILL_MAX_PER_REQUEST:
            break
        row = metadata_map.get(name) or {}
        if row.get('size'):
            continue
        try:
            props = app.get_media_properties('image', app._blob_name_from_metadata(row, name))
        except Exception:
            break  # storage hiccup: stop backfilling, listing still works
        size_val = int(props.get('size') or 0)
        if not size_val:
            continue
        updates: app.Dict[str, object] = {'size': size_val}
        lm = props.get('last_modified')
        if lm is not None:
            updates['lastModified'] = lm.isoformat()
        try:
            app._update_metadata_entity_fields(user_id, name, updates)
            row.update(updates)
            props_backfilled += 1
        except Exception:
            break

    pid_to_name, _ = app._load_people_name_index(user_id)
    photos = app._build_photo_summaries_page(
        user_id,
        [(filename, metadata_map[filename]) for filename in selected],
        pid_to_name,
    )

    payload = {'photos': photos, 'total': total}
    if search_db.is_building(user_id):
        payload['indexPartial'] = True       # first build still running: more photos will appear
    return app.jsonify(payload)


def _tile_rows_for_page(db, user_id: str, filenames):
    """Page rows served from the library database instead of one table read each (GALLERY_PAGES_FROM_DB).

    Only settled rows that need no backfill and that this process has not written lately qualify; every other row
    on the page is read live, so processing progress and fresh edits show immediately."""
    if not app.GALLERY_PAGES_FROM_DB or not filenames:
        return {}
    try:
        with app.perf_instrumentation.span('list.tile_rows', n=len(filenames)):
            tiles = db.tile_rows(filenames, user_id)
    except Exception:
        app.app.logger.warning('Tile rows unavailable; reading the page from the table', exc_info=True)
        return {}
    fresh = app.recent_writes.recent(user_id, tiles)
    return {name: row for name, row in tiles.items()
            if name not in fresh and row.get('uploadDate') and row.get('size')}


def _page_entities(db, user_id: str, names, **live_options):
    """The full rows for one page of filenames: tile rows from the library database where they qualify (see
    _tile_rows_for_page), a live table read for the rest."""
    tiles = _tile_rows_for_page(db, user_id, names)
    missing = [name for name in names if name not in tiles]
    fetched = app._get_metadata_entities(user_id, missing, **live_options) if missing else {}
    fetched.update(tiles)
    return fetched


@photos_bp.route('/photos/date-position', methods=['GET'])
@photos_bp.route('/photos/date-position/', methods=['GET'])
@photos_bp.route('/api/photos/date-position', methods=['GET'])
@photos_bp.route('/api/photos/date-position/', methods=['GET'])
def photo_date_position():
    try:
        raw_date = (app.request.args.get('date') or '').strip()
        day = date.fromisoformat(raw_date)
        rating = max(0, min(5, int(app.request.args.get('rating', 0))))
        min_rating = max(0, min(5, int(app.request.args.get('minRating', 0))))
        min_likes = max(0, int(app.request.args.get('minLikes', 0)))
    except ValueError:
        return app.jsonify({'error': 'Invalid date or filter parameters.'}), 400

    user_id, error = app._require_user_id()
    if error:
        return error
    db = app._open_library_db(user_id)
    if db is None:
        if _library_has_metadata_rows(user_id) is False:
            return app.jsonify({'offset': 0, 'filename': '', 'total': 0})
        return app.jsonify({'offset': 0, 'filename': '', 'total': 0, 'indexBuilding': True})
    try:
        end_ts = datetime.combine(day, time.max, tzinfo=timezone.utc).timestamp()
        offset, total, filename = db.capture_date_position(
            date_end_ts=end_ts, rating=rating, min_rating=min_rating, min_likes=min_likes,
            media=(app.request.args.get('media') or '').strip().lower(),
        )
    except Exception as exc:
        app.app.logger.exception('Photo date-position query failed')
        search_db.report_failure(db, exc)
        return app.jsonify({'error': 'Unable to read photo metadata.', 'retryable': True}), 503
    return app.jsonify({'offset': offset, 'filename': filename, 'total': total})

@photos_bp.route('/photos/lookup/<path:filename>', methods=['GET'])
@photos_bp.route('/photos/lookup/<path:filename>/', methods=['GET'])
@photos_bp.route('/api/photos/lookup/<path:filename>', methods=['GET'])
@photos_bp.route('/api/photos/lookup/<path:filename>/', methods=['GET'])
def lookup_photo(filename: str):
    # Exact-filename point lookup for deep links (e.g. "view in library" from a
    # page that doesn't otherwise share the gallery's paginated listing), so the
    # caller doesn't need to guess a page offset or rely on fuzzy search ranking.
    user_id, error = app._require_user_id()
    if error:
        return error
    safe_name = app._validate_media_filename(filename)
    if not safe_name:
        return app.jsonify({'error': 'Invalid filename'}), 400
    metadata = app._get_metadata_entity(user_id, safe_name)
    if not metadata or metadata.get('processing_state') == 'deleted':
        return app.jsonify({'error': 'Not found'}), 404
    pid_to_name, _ = app._load_people_name_index(user_id)
    return app.jsonify({'photo': app._build_photo_summary(user_id, safe_name, metadata, include_props=False, pid_to_name=pid_to_name)})

@photos_bp.route('/api/photos/media-token', methods=['GET'])
def photos_media_token():
    """Container-scoped, read-only tokens for every thumbnail, preview, and
    full-resolution original -- one call per session (plus periodic silent
    refreshes while the tab is visible), not one per photo/page.

    The browser builds ``{baseUrl}/{blobName}?{sas}`` itself (the physical blob
    name -- anonymousImageId or filename -- is the SAME across all three tiers,
    just a different container/prefix: thumbnail blob as-is, preview under
    ``preview/``, full-res in the separate image-container token below; a
    photo with versioned derivatives gets its preview and original names from
    the sort index, see storage_utils._sort_index_media_names), so
    loading photos involves no backend call and no per-photo signing. Each
    token is short-lived (MEDIA_TOKEN_SAS_TTL_SECONDS, independent of the
    shared day-long delegation key still used to sign it -- see
    _stable_container_read_sas's ttl_seconds) rather than day-aligned: an idle
    tab's cached token stops working on its own once the backend scales to
    zero on inactivity, with no server-side revocation needed (which would
    affect the whole storage account, not just one session). mediaToken.ts
    refetches well before expiry while the tab is visible, so this is meant to
    be invisible during actual use. The browser attempts a blob directly even
    before its thumbnail/preview is known to exist yet (see _sort_index_row /
    _build_photo_summary, which expose the blob name unconditionally rather
    than gating on *_status=='done'); a not-yet-generated blob 404s and the
    client shows a "preparing" placeholder instead of calling back here to
    ask first."""
    user_id, error = app._require_user_id()
    if error:
        return error
    if app.MEDIA_URL_MODE != 'sas' or not app.blob_service_client or not app.account_name:
        return app.jsonify({'available': False})
    ttl = app.MEDIA_TOKEN_SAS_TTL_SECONDS
    try:
        base_url, sas, expires_at = app._stable_container_read_sas(app.BLOB_THUMBNAIL_CONTAINER, ttl_seconds=ttl)
    except Exception:
        app.app.logger.exception('Failed to mint media token for %s', user_id)
        return app.jsonify({'available': False})
    payload = {
        'available': True,
        'baseUrl': base_url,
        'sas': sas,
        'expiresAt': expires_at,
        'previewPrefix': 'preview/',
    }
    # Face crops (the People avatars) live in their own container under a per-user prefix; one more
    # token lets the browser build every avatar URL itself instead of calling /api/faces/crop/<id>.
    try:
        cover_base, cover_sas, _ = app._stable_container_read_sas(app.BLOB_COVER_CONTAINER, ttl_seconds=ttl)
        payload['cover'] = {
            'baseUrl': cover_base,
            'sas': cover_sas,
            'prefix': f"{app.hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}/",
        }
    except Exception:
        app.app.logger.warning('Failed to mint face-crop token for %s', user_id, exc_info=True)
    # Full-resolution originals live in their own container (BLOB_IMAGE_CONTAINER,
    # not BLOB_THUMBNAIL_CONTAINER) under the same physical blob name as the
    # thumbnail/preview -- one more token lets the browser build the full-res
    # URL itself too (full-res button, video playback) instead of a per-file
    # /api/photos/access-batch round trip. A stopped library gets none, so
    # originals stop loading once the browser's last token expires.
    if not app._library_is_suspended(user_id):
        try:
            image_base, image_sas, _ = app._stable_container_read_sas(app.BLOB_IMAGE_CONTAINER, ttl_seconds=ttl)
            payload['image'] = {'baseUrl': image_base, 'sas': image_sas}
        except Exception:
            app.app.logger.warning('Failed to mint image-container token for %s', user_id, exc_info=True)
    response = app.jsonify(payload)
    # Must stay well under the SAS's own ttl -- an HTTP-cached response past
    # that point would hand back an already-expired token without even making
    # a real request. mediaToken.ts's own freshness check is the real
    # staleness guard; this just stops a same-second duplicate request from
    # re-minting (previously 1h, safe when tokens were day-long).
    response.headers['Cache-Control'] = f'private, max-age={max(0, ttl - 60)}'
    return response

@photos_bp.route('/photos/lookup-batch', methods=['POST'])
@photos_bp.route('/api/photos/lookup-batch', methods=['POST'])
def lookup_photos_batch():
    # Batched counterpart to lookup_photo, for deep links that need to pull
    # in several specific photos at once (e.g. "open N selected photos in
    # Workbench") without N round trips.
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    raw = data.get('filenames')
    # Client holds a media token and builds thumbnail URLs itself -- skip signing.
    app.g.direct_media = bool(data.get('directMedia'))
    if not isinstance(raw, list) or not raw:
        return app.jsonify({'error': 'filenames must be a non-empty list', 'code': 'invalid_filenames'}), 400
    if len(raw) > 200:
        return app.jsonify({'error': 'Too many filenames', 'code': 'too_many_filenames'}), 400
    pid_to_name, _ = app._load_people_name_index(user_id)
    safe_names = []
    for raw_name in raw:
        safe_name = app._validate_media_filename(str(raw_name or ''))
        if safe_name:
            safe_names.append(safe_name)
    # _get_metadata_entities batches 15 names per "RowKey eq .. or .." query
    # (~N/15 round trips) instead of one point read per filename -- same
    # helper the gallery/trash pages already use for their per-page reads.
    # expected_batches is logged alongside the span so the storage-call
    # reduction (N point reads -> ~N/15 queries) is readable directly from
    # this line instead of requiring a diff against the request's io_top.
    with app.perf_instrumentation.span(
        'lookup_batch.metadata_reads', n=len(safe_names),
        expected_batches=-(-len(safe_names) // 15) if safe_names else 0,
    ):
        entities_by_name = app._get_metadata_entities(user_id, safe_names)
    photos = []
    for safe_name in safe_names:
        metadata = entities_by_name.get(safe_name)
        if not metadata or metadata.get('processing_state') == 'deleted':
            continue
        photos.append(app._build_photo_summary(user_id, safe_name, metadata, include_props=False, pid_to_name=pid_to_name))
    return app.jsonify({'photos': photos})

@photos_bp.route('/photos/timeline', methods=['GET'])
@photos_bp.route('/photos/timeline/', methods=['GET'])
@photos_bp.route('/api/photos/timeline', methods=['GET'])
@photos_bp.route('/api/photos/timeline/', methods=['GET'])
def photos_timeline():
    # Single compact year/month/day summary for the client-side zoomable
    # timeline (see timeline_metadata.build_timeline_summary). Reuses the same
    # cached full-partition scan as /photos, so a newly-uploaded photo appears
    # here within the same staleness window (METADATA_SCAN_CACHE_TTL_SECONDS)
    # it appears in the gallery, with no separate cache/invalidation to manage.
    #
    # allow_sync_build=False: fetched unconditionally on every session start
    # (GalleryPage's Months/Years zoom levels) alongside several other
    # requests, so a genuinely cold account (no listing-index blob yet) gets
    # an empty timeline back immediately instead of blocking ~47-80s on a
    # full Table scan -- which, on this backend's 1-worker/2-thread gunicorn
    # config, was occupying both available threads and queuing every other
    # request behind it. See the 2026-09-29 forenkla-qa HAR investigation
    # (same fix as /explore).
    user_id, error = app._require_user_id()
    if error:
        return error
    # Serve the PRECOMPUTED summary (built on tools after each index build, see
    # refresh_user_timeline_summary) -- never load the listing index into this
    # process. Cold account: empty timeline now, nudge tools to build it.
    # Read from the library database (up to date with every delta); the precomputed blob is the
    # fallback when no database is available on this replica yet.
    summary = None
    try:
        db = search_db.open_database(user_id)
        if db is not None:
            summary = db.timeline_summary()
    except Exception:
        app.app.logger.warning('Timeline from the library database failed', exc_info=True)
    if summary is None:
        summary = storage_utils.load_timeline_summary(user_id)
    if summary is None:
        try:
            app._trigger_indexer_rebuild(user_id)
        except Exception:
            pass
        return app.jsonify(app.build_timeline_summary([]))
    return app.jsonify(summary)

SEARCH_MAX_PAGE = int(__import__('os').getenv('SEARCH_MAX_PAGE', '500'))
SEARCH_WINDOW = int(__import__('os').getenv('SEARCH_DB_CANDIDATE_LIMIT', '1000'))
_SEARCH_WINDOW_TTL_SECONDS = float(__import__('os').getenv('SEARCH_WINDOW_CACHE_SECONDS', '45'))
_SEARCH_WINDOW_CACHE: dict = {}
_SEARCH_WINDOW_LOCK = __import__('threading').Lock()


def _search_window_cached(key):
    """Paging through one query's results must not re-score the ranked window on every page."""
    import time as _time
    with _SEARCH_WINDOW_LOCK:
        hit = _SEARCH_WINDOW_CACHE.get(key)
        if hit is not None and _time.monotonic() - hit[0] < _SEARCH_WINDOW_TTL_SECONDS:
            return hit[1]
    return None


def _search_window_store(key, window) -> None:
    import time as _time
    with _SEARCH_WINDOW_LOCK:
        _SEARCH_WINDOW_CACHE[key] = (_time.monotonic(), window)
        while len(_SEARCH_WINDOW_CACHE) > 6:       # a window is a few MB: keep only the latest queries
            oldest = min(_SEARCH_WINDOW_CACHE, key=lambda k: _SEARCH_WINDOW_CACHE[k][0])
            _SEARCH_WINDOW_CACHE.pop(oldest, None)


def _build_search_window(
    db, user_id, tokens, match_terms, person_ids, matched_person_groups, matched_location_terms,
    capture_start, capture_end, start_day, end_day, pid_to_name, has_context_intent,
):
    """Score the best SEARCH_WINDOW candidates exactly (filters, lexical score, buckets), best first."""
    with app.perf_instrumentation.span('search.candidates', user=user_id):
        candidates = db.candidates_with_ids(
            match_terms, person_ids=person_ids, person_groups=matched_person_groups,
            capture_start_day=start_day, capture_end_day=end_day, limit=SEARCH_WINDOW)
    scored: app.List[app.Tuple[float, str, app.Dict]] = []
    fallback_scored: app.List[app.Tuple[float, str, app.Dict]] = []
    with app.perf_instrumentation.span('search.score', user=user_id, candidates=len(candidates)):
        for _row_id, filename, row in candidates:
            row = app._metadata_with_people_names(row, pid_to_name)

            # Tier 1: hard filters. A row failing any of these is excluded
            # unconditionally, before scoring ever runs.
            if not app._row_passes_search_filters(row, capture_start, capture_end, matched_person_groups, matched_location_terms):
                continue

            # Tier 2: lexical scoring (semantic/CLIP scoring needs an embedding
            # model, which this torch-less role does not run).
            exif_data = app.parse_exif_data(row.get('exifData', '{}'))
            score, lexical_score, semantic_text = app._score_search_row(
                user_id, tokens, filename, row, exif_data,
                query_embedding=[],
                vector_scores={},
                current_embedding_version='',
                semantic_threshold=1.0,
                matched_person_groups=matched_person_groups,
                matched_location_terms=matched_location_terms,
            )
            if score <= 0:
                continue

            # Tier 3: bucketing/ranking.
            if app._search_row_belongs_in_fallback_bucket(
                score, lexical_score, semantic_text, tokens, filename, row,
                has_context_intent=has_context_intent,
            ):
                fallback_scored.append((score, filename, row))
            else:
                scored.append((score, filename, row))

    fallback_notice = None
    if has_context_intent and not scored and fallback_scored:
        modifier = tokens.get('modifiers', [''])[0]
        obj = tokens.get('required_object', [''])[0]
        fallback_notice = f"No {modifier} {obj} found. Showing {obj} results instead."
        scored = fallback_scored
    scored.sort(key=lambda item: item[0], reverse=True)
    return {
        'scored': scored, 'fallback_notice': fallback_notice,
        'candidate_ids': [row_id for row_id, _name, _row in candidates],
        'candidate_count': len(candidates),
        'saturated': len(candidates) >= SEARCH_WINDOW,
    }


def _search_place(place: str, offset: int, limit: int):
    """GET /photos/search?place=<Explore place label>: one page of exactly
    the photos the Explore card counted (see search_photos)."""
    import explore_things
    from summary_incremental import SummarySchemaMissing

    user_id, error = app._require_user_id()
    if error:
        return error
    with app.perf_instrumentation.span('search.open_db', user=user_id):
        db = search_db.open_database(user_id)
    if db is None:
        if search_db.needs_build(user_id):
            app._trigger_indexer_rebuild(user_id, reason='no-search-db')
        return app.jsonify({'photos': [], 'total': 0, 'searchIndexBuilding': True})
    try:
        names, total = db.place_page(explore_things.place_keys_for_label(place), offset=offset, limit=limit)
    except SummarySchemaMissing:
        # A database from before the summary schema: have it compacted and say so.
        app._trigger_indexer_rebuild(user_id, reason='no-place-summary')
        return app.jsonify({'photos': [], 'total': 0, 'searchIndexBuilding': True})
    app.g.direct_media = app.request.args.get('directMedia') in ('1', 'true')
    pid_to_name, _ = app._load_people_name_index(user_id)
    with app.perf_instrumentation.span('search.page_metadata', n=len(names)):
        fetched = _page_entities(db, user_id, names, point_reads=True)
    page_pairs = [
        (name, fetched.get(name)) for name in names
        if fetched.get(name) and fetched[name].get('processing_state') != 'deleted'
    ]
    photos = app._build_photo_summaries_page(user_id, page_pairs, pid_to_name)
    label = explore_things.clean_summary({'places': [{'label': place}]})['places'][0]['label']
    payload = {'photos': photos, 'total': total, 'offset': offset, 'hasMore': offset + limit < total,
               'matchedLocations': [label], 'place': label}
    if search_db.is_building(user_id):
        payload['indexPartial'] = True
    return app.jsonify(payload)


@photos_bp.route('/photos/search', methods=['GET'])
@photos_bp.route('/photos/search/', methods=['GET'])
@photos_bp.route('/api/photos/search', methods=['GET'])
@photos_bp.route('/api/photos/search/', methods=['GET'])
def search_photos():
    # Server-side search over the library's SQLite (FTS5) search database -- see
    # search_db.py. The database lives on this replica's LOCAL EPHEMERAL disk
    # (copied once per library version from Blob Storage, and prefetched at
    # session start), so a query is: bm25 candidate selection in SQLite, then the
    # unchanged scoring code on a few thousand candidate rows. No index is held in
    # memory, which is what made the old in-memory approach OOM the 1Gi backend.
    # Browser-side search has been removed; this is the only search path.
    query = (app.request.args.get('q') or '').strip()
    # An Explore place card ("Noida, India · 3") opens a real place filter
    # rather than a text search for its label: the text search matched every
    # photo whose location text contained any of the words ("India" -> all 8
    # India photos), so the count on the card and the count that opened never
    # agreed. The filter reads the same place membership the card was counted
    # from, so they agree by construction.
    place = (app.request.args.get('place') or '').strip()
    if not query and not place:
        return app.jsonify({'photos': [], 'total': 0})

    try:
        offset = max(0, int(app.request.args.get('offset', '0')))
        # Any page of the result set can be requested (there is no 200-result ceiling); one request
        # is bounded only so a single response stays a sensible size.
        limit = max(1, min(SEARCH_MAX_PAGE, int(app.request.args.get('limit', '24'))))
    except ValueError:
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400

    if place:
        return _search_place(place, offset, limit)

    capture_start, capture_end = app._parse_capture_range_args()
    # Bare year in the query text ("beach 2022") narrows to that calendar year,
    # same as if the user had set the explicit date-range control -- only when
    # they didn't already set one, so it never overrides a real choice.
    matched_year = None
    if capture_start is None and capture_end is None:
        year_match = app.re.search(r'\b(19|20)\d{2}\b', query)
        if year_match:
            matched_year = int(year_match.group(0))
            capture_start = app.datetime(matched_year, 1, 1, tzinfo=app.timezone.utc)
            capture_end = app.datetime(matched_year, 12, 31, tzinfo=app.timezone.utc)

    user_id, error = app._require_user_id()
    if error:
        return error

    with app.perf_instrumentation.span('search.open_db', user=user_id):
        db = search_db.open_database(user_id)
    if db is None:
        # No current search database yet (new library / first deploy): have tools
        # build it and tell the client, instead of scanning the library here.
        if search_db.needs_build(user_id):
            app._trigger_indexer_rebuild(user_id, reason='no-search-db')
        return app.jsonify({'photos': [], 'total': 0, 'searchIndexBuilding': True})

    pid_to_name, name_to_ids = app._load_people_name_index(user_id)
    matched_person_groups = app._matched_query_people_groups(query, name_to_ids)
    query_norm = app._normalize_search_phrase(query)
    matched_location_terms = [
        # the substring test is a cheap necessary condition: most of a library's hundreds of place names are absent
        term for term in db.location_terms() if term in query_norm and app.re.search(rf'(^| ){app.re.escape(term)}( |$)', query_norm)
    ]
    tokens = app.parse_search_query(query)
    try:
        app._expand_tokens_with_tag_embeddings(tokens, user_id)
    except Exception:
        app.app.logger.warning('Tag-embedding query expansion failed for %s', user_id, exc_info=True)
    has_context_intent = bool(tokens.get('required_object') and tokens.get('modifiers'))

    app.g.direct_media = app.request.args.get('directMedia') in ('1', 'true')   # thumbnail blob names, no per-photo URL signing
    start_day = capture_start.date().toordinal() if capture_start else None
    end_day = capture_end.date().toordinal() if capture_end else None
    match_terms = search_db.match_terms(tokens)
    person_ids = [pid for group in matched_person_groups for pid in group]
    # Person names are joined at read time. A rename changes ranking/filtering
    # even though no photo delta or database revision is needed.
    cache_key = (user_id, db.path, db.applied_seq(), tuple(sorted(pid_to_name.items())), query, start_day, end_day)
    window = _search_window_cached(cache_key)
    if window is None:
        window = _build_search_window(
            db, user_id, tokens, match_terms, person_ids, matched_person_groups, matched_location_terms,
            capture_start, capture_end, start_day, end_day, pid_to_name, has_context_intent)
        _search_window_store(cache_key, window)
    scored = window['scored']
    fallback_notice = window['fallback_notice']
    window_len = len(scored)

    # The ranked window covers the best SEARCH_WINDOW candidates; when the match set is bigger,
    # the rest follows it newest-first (see SearchDatabase.tail_rows) and ``total`` is exact.
    tail_total = 0
    if window['saturated']:
        tail_total = window.get('tail_total')
        if tail_total is None:       # counted once per cached window, not on every page of the same query
            with app.perf_instrumentation.span('search.count', user=user_id):
                tail_total = max(0, db.count_matches(
                    match_terms, person_ids=person_ids, person_groups=matched_person_groups,
                    capture_start_day=start_day, capture_end_day=end_day) - window['candidate_count'])
            window['tail_total'] = tail_total
    total = window_len + tail_total

    selected = scored[offset:offset + limit]
    tail_pairs: app.List[app.Tuple[str, app.Dict]] = []
    if tail_total and offset + limit > window_len:
        want = offset + limit - max(offset, window_len)
        with app.perf_instrumentation.span('search.tail', user=user_id, offset=max(0, offset - window_len), limit=want):
            tail_pairs = db.tail_rows(
                match_terms, person_ids=person_ids, person_groups=matched_person_groups,
                capture_start_day=start_day, capture_end_day=end_day, exclude_ids=window['candidate_ids'],
                offset=max(0, offset - window_len), limit=want)
        # Same hard filters as the window (location is the one SQL does not apply).
        tail_pairs = [
            (name, app._metadata_with_people_names(row, pid_to_name)) for name, row in tail_pairs
            if app._row_passes_search_filters(
                app._metadata_with_people_names(row, pid_to_name), capture_start, capture_end,
                matched_person_groups, matched_location_terms)
        ]
    selected = [*selected, *[(0.0, name, row) for name, row in tail_pairs]]

    # The stored rows are intentionally reduced (search fields only); the page
    # being returned needs the full metadata (rating, likes, rotation, status...),
    # so point-read just these few photos, in parallel.
    with app.perf_instrumentation.span('search.page_metadata', n=len(selected)):
        fetched = _page_entities(db, user_id, [filename for _, filename, _ in selected], point_reads=True)
    full_rows = [(filename, fetched.get(filename)) for _, filename, _ in selected]
    page_pairs = [
        (filename, metadata) for filename, metadata in full_rows
        if metadata and metadata.get('processing_state') != 'deleted'
    ]
    photos = app._build_photo_summaries_page(user_id, page_pairs, pid_to_name)

    response_payload = {'photos': photos, 'total': total, 'offset': offset, 'hasMore': offset + limit < total}
    if window['saturated']:
        response_payload['rankedWindow'] = window_len   # results past this position are newest-first
    if fallback_notice:
        response_payload['searchNotice'] = fallback_notice
    # Surfaces why results matched (person/location chips in the UI).
    if matched_person_groups:
        matched_people = sorted({
            pid_to_name[group[0]] for group in matched_person_groups if group and pid_to_name.get(group[0])
        })
        if matched_people:
            response_payload['matchedPeople'] = matched_people
        # Per-person match counts over the full scored set (pre-pagination).
        people_detail = []
        for group in matched_person_groups:
            if not group:
                continue
            person_id = group[0]
            name = pid_to_name.get(person_id)
            if not name:
                continue
            group_ids = set(group)
            count = 0
            for _, _, row in scored:
                try:
                    row_people_ids = set(app.json.loads(row.get('peopleIds', '[]') or '[]'))
                except Exception:
                    row_people_ids = set()
                if row_people_ids & group_ids:
                    count += 1
            people_detail.append({'personId': person_id, 'name': name, 'count': count})
        if people_detail:
            people_detail.sort(key=lambda item: item['count'], reverse=True)
            response_payload['matchedPeopleDetail'] = people_detail
    if matched_location_terms:
        response_payload['matchedLocations'] = [app._smart_album_title(term) for term in matched_location_terms]
    if matched_year:
        response_payload['matchedYear'] = matched_year
    if search_db.is_building(user_id):
        response_payload['indexPartial'] = True   # first build still running: more photos will appear
    return app.jsonify(response_payload)

@photos_bp.route('/api/photos/sort-index', methods=['GET'])
def photos_sort_index():
    # Hands the browser a direct SAS URL to the per-user sort-index blob
    # (filename/captureDate/rating/likes/uploadDate only) -- see
    # localSortIndex.ts on the frontend, which downloads this once per
    # session and does its own local sort/paginate over it so /photos page
    # requests don't have to materialize and sort the whole library
    # server-side. Own manifest/dirty-cycle, independent of the lexical
    # index -- see get_user_sort_index's module comment in storage_utils.py.
    # Mirrors photos_search_index below almost exactly, just without the
    # vector-index/people-name-index payload this doesn't need -- EXCEPT for
    # status code on the "not available" case: this endpoint gates the
    # primary gallery load (see fetchPhotos in store.tsx), unlike
    # photos_search_index which only gates a bonus search feature. A plain
    # 503 here would hit httpClient.ts's cold-start retry loop (any 503 is
    # treated as "ingress rejected before reaching the app, safe to retry" --
    # see isRetriableColdStart), stalling the gallery for up to ~90s of
    # retries before the frontend's own fallback-to-legacy-endpoint path ever
    # gets a chance to run. 200 with available:false lets the frontend react
    # immediately.
    user_id, error = app._require_user_id()
    if error:
        return error
    # Manifest-only read, same reasoning as photos_search_index above: minting
    # the SAS URL needs the manifest's version fields, not the data blob in
    # backend memory. get_user_sort_index would load+cache the whole sort blob
    # here. A not-yet-built library returns available:false immediately (the
    # frontend falls back to the legacy endpoint for that one load); a dirty
    # index is served as-is while a rebuild is kicked on the tools role.
    try:
        sort_summary = app.get_index_manifest_summary(user_id, 'sort')
    except Exception:
        sort_summary = None
    if sort_summary is None:
        return app.jsonify({'available': False})
    # Past this size the file is too big for a browser to download and sort (about 180 MB at a
    # million photos). Tell the client up front so it pages from the server instead, without
    # fetching anything or retrying.
    if sort_summary.get('row_count', 0) > SORT_INDEX_CLIENT_MAX_ROWS:
        return app.jsonify({'available': False, 'reason': 'library_too_large', 'rowCount': sort_summary['row_count']})
    if sort_summary.get('dirty'):
        app._trigger_indexer_rebuild(user_id, reason='sort-dirty', scope='light')
    elif sort_summary.get('schema_version') and sort_summary.get('schema_version') != app.SORT_INDEX_SCHEMA_VERSION:
        # Schema-only staleness (e.g. a field's gating semantics changed server-side,
        # no underlying photo data changed) never sets the normal dirty flag, so
        # without this a library that's gone quiet (no uploads/edits since the
        # schema changed) would serve its stale snapshot forever -- the light job's
        # ensure_user_sort_index_current only runs when SOMETHING triggers a light
        # rebuild in the first place. A missing schema_version (manifest predates
        # this field entirely) is treated as current, not stale, to avoid pointlessly
        # rebuilding every pre-existing manifest on this deploy's first read.
        app._trigger_indexer_rebuild(user_id, reason='schema-upgrade', scope='light')
    delta_seq = int(sort_summary.get('delta_seq') or 0)
    if delta_seq and not storage_utils.sort_index_deltas_present(user_id, delta_seq):
        # The manifest outlived its correction slips (a rebuild removed them).
        # Serving their URLs would 404 in every browser; rebuild and let the
        # client use the legacy listing until the fresh base is published.
        app._trigger_indexer_rebuild(user_id, reason='sort-delta-missing', scope='light')
        return app.jsonify({'available': False})
    try:
        container_name, blob_name = app.get_sort_index_blob_location(user_id)
        index_url, expires_at = app._create_stable_read_sas_url(container_name, blob_name)
        delta_urls = []
        if delta_seq:
            for seq in range(1, delta_seq + 1):
                delta_name = storage_utils._sort_index_delta_blob_name(user_id, seq)
                delta_urls.append(app._create_stable_read_sas_url(container_name, delta_name)[0])
    except Exception:
        app.app.logger.exception('Failed to mint sort index SAS URL for %s', user_id)
        return app.jsonify({'available': False})
    return app.jsonify({
        'available': True,
        'indexUrl': index_url,
        'expiresAt': expires_at,
        'sourceVersion': sort_summary.get('source_version'),
        'updatedAt': sort_summary.get('updated_at'),
        'deltaSeq': int(sort_summary.get('delta_seq') or 0),
        'deltaUrls': delta_urls,
    })

@photos_bp.route('/api/photos/index-status', methods=['GET'])
def photos_index_status():
    # The "do my derived index files exist?" check the frontend hits at
    # session start (and the gate the backend uses before minting SAS tokens
    # for those files). Read-only and cheap -- get_user_index_readiness reads
    # only the small per-index manifest blobs, never scans the metadata table
    # and never kicks a rebuild. Backend deliberately does NOT build indexes
    # anymore (that scan OOM-ed this 1Gi container): when this returns
    # ready:false the frontend asks the `tools` role (2vCPU/4Gi) to build them
    # via POST /api/tools/indexes/build, then polls tools until ready and comes
    # back here / to the SAS-mint routes. See routes/tools.py.
    user_id, error = app._require_user_id()
    if error:
        return error
    indexes = app.get_user_index_readiness(user_id)
    ready = all(indexes.values())
    if ready:
        # Session start: fill the shared volume with every index's current
        # version in the background (single-flight, cooled down) so this
        # session's loads -- on any replica/role -- come off local disk.
        app.warm_user_index_files_async(user_id)
        # ...and put the search database on this replica's ephemeral disk.
        search_db.warm_async(user_id)
    try:
        building = bool(search_db.is_building(user_id))
    except Exception:
        building = False
    # What the library database holds right now (read from its manifest, no table scan): lets anyone tell
    # "empty / still being built" from "populated" without guessing.
    try:
        manifest = search_db.load_manifest(user_id)
        library_db = {
            'rowCount': int(manifest.get('rowCount') or 0),
            'deltaSeq': int(manifest.get('deltaSeq') or 0),
            'schemaVersion': manifest.get('schemaVersion'),
            'building': bool(manifest.get('building')),
        }
    except Exception:
        library_db = None
    empty_library = False
    if not ready and not building and _library_has_metadata_rows(user_id) is False:
        empty_library = True
        ready = True
    payload = {'ready': ready, 'indexes': indexes, 'building': building, 'libraryDb': library_db}
    if empty_library:
        payload['emptyLibrary'] = True
    if app.request.args.get('diagnostics') in ('1', 'true'):
        # For environments without a log workspace: how many messages are waiting in each work queue, and
        # which processing mode this app is running, so "is anything reaching ipworker?" can be answered
        # from the browser (GET /api/photos/index-status?diagnostics=1).
        queues = {}
        for label, client in (('ipwork', app.ipwork_queue_client), ('clustering', app.clustering_queue_client),
                              ('libraryOps', app.library_ops_queue_client)):
            if client is None:
                queues[label] = None
                continue
            try:
                queues[label] = int(client.get_queue_properties().approximate_message_count)
            except Exception as exc:
                queues[label] = f'error: {type(exc).__name__}'
        payload['diagnostics'] = {'queues': queues}
    return app.jsonify(payload)

def _parse_filenames_request():
    """Shared body parsing for the trash-family endpoints: {filenames: [...]}
    -> (valid_names, errors) with each name run through _validate_media_filename
    and de-duped, same contract delete_multiple_photos always used."""
    data = app.request.get_json(silent=True) or {}
    filenames = data.get('filenames', [])
    if not isinstance(filenames, list) or len(filenames) == 0:
        return [], ['Invalid request']
    valid_names = []
    errors = []
    seen = set()
    for filename in filenames:
        safe_name = app._validate_media_filename(filename)
        if not safe_name:
            errors.append(f'{filename}: Invalid filename')
            continue
        if safe_name in seen:
            continue
        seen.add(safe_name)
        valid_names.append(safe_name)
    return valid_names, errors


@photos_bp.route('/photos/delete', methods=['POST'])
@photos_bp.route('/photos/delete/', methods=['POST'])
@photos_bp.route('/api/photos/delete', methods=['POST'])
@photos_bp.route('/api/photos/delete/', methods=['POST'])
def delete_multiple_photos():
    """Soft-delete: moves photos to trash (processing_state='deleted' +
    deletedAt stamped) instead of removing them outright. Blob, faces, album
    membership, and job rows are left untouched so restore is a pure flag
    flip -- see app._mark_processing_deleted_for_file. The real, irreversible
    delete now lives at /photos/trash/purge (and the retention sweep), both
    backed by app._hard_delete_photos_now, which still does everything this
    endpoint used to do directly."""
    user_id, error = app._require_user_id()
    if error:
        return error

    valid_names, errors = _parse_filenames_request()
    deleted = []
    if not valid_names:
        return app.jsonify({'deleted': deleted, 'errors': errors, 'success': False})
    if len(valid_names) > app.BULK_MUTATION_MAX_ITEMS:
        return app.jsonify({
            'error': f'Too many photos; maximum is {app.BULK_MUTATION_MAX_ITEMS}',
            'success': False,
        }), 413

    if len(valid_names) >= app.BULK_MUTATION_ASYNC_THRESHOLD:
        queued = app._enqueue_photo_soft_delete_job(user_id, valid_names)
        if queued.get('status') != 'queued':
            return app.jsonify({'error': 'Could not queue photo delete', **queued, 'success': False}), 503
        return app.jsonify({
            **queued,
            'accepted': len(valid_names),
            'deleted': [],
            'errors': errors,
            'success': True,
        }), 202

    result = app._soft_delete_photos_now(user_id, valid_names)
    result['errors'] = errors + list(result.get('errors') or [])
    return app.jsonify(result)


@photos_bp.route('/photos/trash', methods=['GET'])
@photos_bp.route('/api/photos/trash', methods=['GET'])
def list_trashed_photos():
    user_id, error = app._require_user_id()
    if error:
        return error

    try:
        offset = max(0, int(app.request.args.get('offset', 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(200, int(app.request.args.get('limit', 50))))
    except (TypeError, ValueError):
        limit = 50

    # Membership comes from the small trash index (a query over just the trashed rows), not a
    # server-side filtered scan of the whole library; only the requested page is read fresh.
    entries = app._trash_index_entries(user_id)
    page_names = [e['RowKey'] for e in entries[offset:offset + limit]]
    fresh = app._get_metadata_entities(user_id, page_names) if page_names else {}
    page, stale = [], []
    for name in page_names:
        row = fresh.get(name)
        if not isinstance(row, dict) or str(row.get('processing_state') or '') != 'deleted':
            stale.append(name)  # purged or restored since it was indexed
            continue
        page.append(row)
    if stale:
        app._trash_index_remove(user_id, stale)
    trashed = entries  # for the totals below: [{'RowKey', 'deletedAt'}], newest first

    retention_days = app.TRASH_RETENTION_DAYS
    pid_to_name, _ = app._load_people_name_index(user_id)
    photos = app._build_photo_summaries_page(
        user_id,
        [(str(row.get('RowKey') or ''), row) for row in page],
        pid_to_name,
    )
    for photo, row in zip(photos, page):
        deleted_at = str(row.get('deletedAt') or '')
        photo['deletedAt'] = deleted_at
        photo['purgeAt'] = app._compute_trash_purge_at(deleted_at, retention_days)

    response_payload = {'photos': photos, 'total': len(trashed) - len(stale), 'offset': offset, 'limit': limit, 'retentionDays': retention_days}
    if trashed:
        # `trashed` is already sorted by deletedAt descending (most recent
        # first), so the oldest deletion -- the one closest to purging -- is
        # the last row. Free to compute: the full list is already in memory
        # for `total` above, no extra scan for the Activity drawer's summary
        # strip ("Recently Deleted -- N photos, purges in M days").
        response_payload['earliestPurgeAt'] = app._compute_trash_purge_at(str(trashed[-1].get('deletedAt') or ''), retention_days)

    return app.jsonify(response_payload)


def _queue_restore(user_id, names, errors):
    queued = app._enqueue_photo_restore_job(user_id, names)
    if queued.get('status') != 'queued':
        return app.jsonify({'error': 'Could not queue photo restore', **queued, 'success': False}), 503
    return app.jsonify({
        **queued,
        'accepted': len(names),
        'restored': [],
        'errors': errors,
        'success': True,
    }), 202


def _trigger_restore_index_rebuilds(user_id, reason):
    """Restore dirties people, sort and albums together (touch_user_* above), so
    request each scope's bounded rebuild. Same path for all three: core tries
    the merge inline, the index worker's queued backstop covers it otherwise.
    One message per scope, rate-limited per user/scope; nothing repeats."""
    for scope in ('people', 'sort', 'albums'):
        try:
            app._trigger_indexer_rebuild(user_id, reason=reason, scope=scope)
        except Exception:
            app.app.logger.warning('Could not trigger %s index rebuild after %s for %s',
                                   scope, reason, user_id, exc_info=True)


def _finish_restore(user_id, restored, reason):
    """Everything that follows the row writes of a restore, timed by stage."""
    stages = {}
    mark = started = app.time.perf_counter()

    def stage(label):
        nonlocal mark
        now = app.time.perf_counter()
        stages[label] = round(now - mark, 3)
        mark = now

    app._invalidate_metadata_scan_cache(user_id)
    try:
        app._set_faces_source_deleted_for_filenames(user_id, restored, False)
    except Exception:
        app.app.logger.warning('Could not mark restored-photo faces visible for %s', user_id, exc_info=True)
    stage('show_faces')
    try:
        app.touch_user_search_indexes_state(user_id, filenames=restored)
    except Exception:
        pass
    stage('touch_search')
    try:
        app.touch_user_people_index_state(user_id)
    except Exception:
        pass
    stage('touch_people')
    _trigger_restore_index_rebuilds(user_id, reason)
    stage('trigger_rebuilds')
    app.app.logger.info('restore timing photos=%d elapsed=%.3fs stages=%s', len(restored),
                        app.time.perf_counter() - started, app.json.dumps(stages))
    return stages


@photos_bp.route('/photos/trash/restore', methods=['POST'])
@photos_bp.route('/api/photos/trash/restore', methods=['POST'])
def restore_trashed_photos():
    user_id, error = app._require_user_id()
    if error:
        return error

    valid_names, errors = _parse_filenames_request()
    if not valid_names:
        return app.jsonify({'restored': [], 'errors': errors, 'success': False})
    if len(valid_names) > app.BULK_MUTATION_MAX_ITEMS:
        return app.jsonify({
            'error': f'Too many photos; maximum is {app.BULK_MUTATION_MAX_ITEMS}',
            'success': False,
        }), 413
    if len(valid_names) >= app.RESTORE_ASYNC_THRESHOLD:
        return _queue_restore(user_id, valid_names, errors)

    result = app._restore_photos_now(user_id, valid_names, reason='photo-restore')
    errors.extend(result['errors'])
    return app.jsonify({'restored': result['restored'], 'errors': errors, 'success': bool(result['restored']), 'timings': result['timings']})


@photos_bp.route('/photos/trash/restore-all', methods=['POST'])
@photos_bp.route('/api/photos/trash/restore-all', methods=['POST'])
def restore_all_trashed_photos():
    """The Activity drawer's "Restore all" strip action -- every currently-
    trashed photo, without the caller needing to already know filenames
    (unlike /photos/trash/restore, which the RecentlyDeletedPage selection
    flow uses). Large sets run as the queued restore job."""
    user_id, error = app._require_user_id()
    if error:
        return error

    names = list(dict.fromkeys(e['RowKey'] for e in app._trash_index_entries(user_id) if e.get('RowKey')))
    if len(names) > app.BULK_MUTATION_MAX_ITEMS:
        names = names[:app.BULK_MUTATION_MAX_ITEMS]
    if len(names) >= app.RESTORE_ASYNC_THRESHOLD:
        return _queue_restore(user_id, names, [])

    result = app._restore_photos_now(user_id, names, reason='photo-restore-all')
    return app.jsonify({'restored': result['restored'], 'errors': result['errors'], 'success': bool(result['restored']), 'timings': result['timings']})


@photos_bp.route('/api/jobs/<job_id>/failed-items', methods=['GET'])
def job_failed_items(job_id: str):
    """Names a finished bulk job could not change, so the browser rolls back only those photos."""
    user_id, error = app._require_user_id()
    if error:
        return error
    row = app._get_job_row(user_id, job_id)
    blob = str((row or {}).get('failedItemsBlob') or '')
    names = []
    if blob and blob.startswith(f'bulk-mutations/{user_id}/'):
        try:
            payload = json.loads(app.download_file_from_blob(app.BLOB_MERGE_PAYLOADS_CONTAINER, blob).decode('utf-8'))
            names = [str(n) for n in payload.get('filenames') or []]
        except Exception:
            app.app.logger.warning('Could not read the failed list of %s', job_id, exc_info=True)
    response = app.jsonify({'jobId': job_id, 'filenames': names})
    response.headers['Cache-Control'] = 'no-store'
    return response


@photos_bp.route('/photos/trash/purge', methods=['POST'])
@photos_bp.route('/api/photos/trash/purge', methods=['POST'])
def purge_trashed_photos():
    """Delete forever: only ever intended for filenames already sitting in
    trash, but doesn't strictly require it -- same irreversible cascade the
    old /photos/delete always ran."""
    user_id, error = app._require_user_id()
    if error:
        return error

    valid_names, errors = _parse_filenames_request()
    if not valid_names:
        return app.jsonify({'deleted': [], 'errors': errors, 'success': False})
    if len(valid_names) > app.BULK_MUTATION_MAX_ITEMS:
        return app.jsonify({
            'error': f'Too many photos; maximum is {app.BULK_MUTATION_MAX_ITEMS}',
            'success': False,
        }), 413

    if len(valid_names) >= min(app.BULK_MUTATION_ASYNC_THRESHOLD, app.PURGE_ASYNC_THRESHOLD):
        queued = app._enqueue_photo_hard_delete_job(user_id, valid_names)
        if queued.get('status') != 'queued':
            return app.jsonify({'error': 'Could not queue photo purge', **queued, 'success': False}), 503
        return app.jsonify({
            **queued,
            'accepted': len(valid_names),
            'deleted': [],
            'errors': errors,
            'success': True,
        }), 202

    deleted, hard_errors = app._hard_delete_photos_now(user_id, valid_names)
    errors.extend(hard_errors)
    return app.jsonify({'deleted': deleted, 'errors': errors, 'success': len(deleted) > 0})

@photos_bp.route('/photos/trash/purge-all', methods=['POST'])
@photos_bp.route('/api/photos/trash/purge-all', methods=['POST'])
def purge_all_trashed_photos():
    """"Delete all" in Recently Deleted: every photo in the trash index, so the
    caller's loaded page(s) never decide what is left behind (same shape as
    /photos/trash/restore-all). Large sets run as the queued purge job."""
    user_id, error = app._require_user_id()
    if error:
        return error

    names = list(dict.fromkeys(e['RowKey'] for e in app._trash_index_entries(user_id) if e.get('RowKey')))
    if not names:
        return app.jsonify({'deleted': [], 'errors': [], 'success': True})
    if len(names) > app.BULK_MUTATION_MAX_ITEMS:
        # Oldest first, so what remains is what would have purged last; a repeat finishes the rest.
        names = names[::-1][:app.BULK_MUTATION_MAX_ITEMS]

    if len(names) >= min(app.BULK_MUTATION_ASYNC_THRESHOLD, app.PURGE_ASYNC_THRESHOLD):
        queued = app._enqueue_photo_hard_delete_job(user_id, names)
        if queued.get('status') != 'queued':
            return app.jsonify({'error': 'Could not queue photo purge', **queued, 'success': False}), 503
        return app.jsonify({**queued, 'accepted': len(names), 'deleted': [], 'errors': [], 'success': True}), 202

    deleted, errors = app._hard_delete_photos_now(user_id, names)
    return app.jsonify({'deleted': deleted, 'errors': errors, 'success': True, 'timings': list(app.PURGE_STAGE_LOG)})


@photos_bp.route('/photos/<filename>/rating', methods=['POST'])
@photos_bp.route('/photos/<filename>/rating/', methods=['POST'])
@photos_bp.route('/api/photos/<filename>/rating', methods=['POST'])
@photos_bp.route('/api/photos/<filename>/rating/', methods=['POST'])
def set_photo_rating(filename: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    rating = data.get('rating', 0)

    if not isinstance(rating, int) or rating < 0 or rating > 5:
        return app.jsonify({'error': 'Rating must be between 0 and 5'}), 400

    try:
        safe_name = app._validate_media_filename(filename)
        if not safe_name:
            return app.jsonify({'error': 'Invalid filename'}), 400
        metadata = app._get_metadata_entity(user_id, safe_name)
        if not metadata:
            return app.jsonify({'error': 'Not found'}), 404
        saved = app._update_metadata_entity_fields(user_id, safe_name, {'rating': rating})
        if saved is None:
            return app.jsonify({'error': 'Could not save rating', 'code': 'metadata_write_failed'}), 503
        return app.jsonify({'success': True, 'filename': filename, 'rating': saved['rating']})
    except Exception as e:
        app.app.logger.exception('set_photo_rating failed')
        return app.jsonify({'error': 'Internal server error'}), 500

@photos_bp.route('/photos/rate-multiple', methods=['POST'])
@photos_bp.route('/photos/rate-multiple/', methods=['POST'])
@photos_bp.route('/api/photos/rate-multiple', methods=['POST'])
@photos_bp.route('/api/photos/rate-multiple/', methods=['POST'])
def rate_multiple_photos():
    """Bulk rating for the Select command bar's "Rate" action -- same
    {filenames: [...]} body shape as /photos/delete, plus a single shared
    rating applied to every valid photo."""
    user_id, error = app._require_user_id()
    if error:
        return error

    data = app.request.get_json(silent=True) or {}
    rating = data.get('rating', 0)
    if not isinstance(rating, int) or rating < 0 or rating > 5:
        return app.jsonify({'error': 'Rating must be between 0 and 5'}), 400

    valid_names, errors = _parse_filenames_request()
    rated = []
    if not valid_names:
        return app.jsonify({'rated': rated, 'errors': errors, 'success': False})

    if len(valid_names) > app.BULK_MUTATION_MAX_ITEMS:
        return app.jsonify({
            'error': f'Too many photos; maximum is {app.BULK_MUTATION_MAX_ITEMS}',
            'success': False,
        }), 413
    if len(valid_names) >= app.PHOTO_METADATA_ASYNC_THRESHOLD:
        queued = app._enqueue_photo_rate_job(user_id, valid_names, rating)
        if queued.get('status') != 'queued':
            return app.jsonify({'error': 'Could not queue the rating', **queued, 'success': False}), 503
        return app.jsonify({
            **queued, 'accepted': len(valid_names), 'rated': [], 'rating': rating, 'errors': errors, 'success': True,
        }), 202

    with app.storage_utils_module.deferred_index_publication(user_id):
        outcomes = app._update_metadata_entities_batch(user_id, valid_names, {'rating': rating})

    for safe_name in valid_names:
        outcome = outcomes.get(safe_name, 'error')
        if outcome == 'saved':
            rated.append(safe_name)
        else:
            errors.append(f"{safe_name}: {'Not found' if outcome == 'not_found' else 'Could not save rating'}")

    return app.jsonify({'rated': rated, 'rating': rating, 'errors': errors, 'success': len(rated) > 0})

@photos_bp.route('/photos/set-capture-date', methods=['POST'])
@photos_bp.route('/photos/set-capture-date/', methods=['POST'])
@photos_bp.route('/api/photos/set-capture-date', methods=['POST'])
@photos_bp.route('/api/photos/set-capture-date/', methods=['POST'])
def set_capture_date_multiple():
    """Give photos a date by hand -- the fix for scans and downloads that carry none.

    Same {filenames: [...]} body as /photos/rate-multiple, plus one shared ``date``
    ("YYYY-MM-DD", or a full ISO time) applied to every valid photo, or null to
    remove the date a person set (the photo falls back to its EXIF/filename date, or
    to undated). A date set here wins over everything the file carries.
    """
    user_id, error = app._require_user_id()
    if error:
        return error

    data = app.request.get_json(silent=True) or {}
    raw_date = data.get('date')
    if raw_date in (None, ''):
        stored = ''
        parsed = None
    else:
        parsed = ordering_utils.parse_user_capture_date(raw_date)
        if parsed is None:
            return app.jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        if parsed.date() > datetime.now(timezone.utc).date() + timedelta(days=1):
            return app.jsonify({'error': 'date cannot be in the future'}), 400
        stored = str(raw_date).strip()

    valid_names, errors = _parse_filenames_request()
    updated = []
    if not valid_names:
        return app.jsonify({'updated': updated, 'errors': errors, 'success': False})

    if len(valid_names) > app.BULK_MUTATION_MAX_ITEMS:
        return app.jsonify({
            'error': f'Too many photos; maximum is {app.BULK_MUTATION_MAX_ITEMS}',
            'success': False,
        }), 413
    if len(valid_names) >= app.PHOTO_METADATA_ASYNC_THRESHOLD:
        queued = app._enqueue_photo_date_job(user_id, valid_names, stored)
        if queued.get('status') != 'queued':
            return app.jsonify({'error': 'Could not queue the date', **queued, 'success': False}), 503
        return app.jsonify({
            **queued, 'accepted': len(valid_names), 'updated': [], 'date': stored or None, 'errors': errors,
            'success': True,
        }), 202

    # One transaction per group of rows, and one index publication for the request (see
    # app._update_metadata_entities_batch and storage_utils.deferred_index_publication).
    with app.storage_utils_module.deferred_index_publication(user_id):
        outcomes = app._update_metadata_entities_batch(user_id, valid_names, {ordering_utils.USER_CAPTURE_FIELD: stored})

    for safe_name in valid_names:
        outcome = outcomes.get(safe_name, 'error')
        if outcome == 'saved':
            updated.append(safe_name)
        else:
            errors.append(f"{safe_name}: {'Not found' if outcome == 'not_found' else 'Could not save date'}")

    return app.jsonify({'updated': updated, 'date': stored or None, 'errors': errors, 'success': len(updated) > 0})

@photos_bp.route('/photos/<filename>/like', methods=['POST'])
@photos_bp.route('/photos/<filename>/like/', methods=['POST'])
@photos_bp.route('/api/photos/<filename>/like', methods=['POST'])
@photos_bp.route('/api/photos/<filename>/like/', methods=['POST'])
def toggle_like_photo(filename: str):
    user_id, error = app._require_user_id()
    if error:
        return error

    try:
        safe_name = app._validate_media_filename(filename)
        if not safe_name:
            return app.jsonify({'error': 'Invalid filename'}), 400
        metadata = app._get_metadata_entity(user_id, safe_name)
        if not metadata:
            return app.jsonify({'error': 'Not found'}), 404
        data = app.request.get_json(silent=True) or {}
        desired = data.get('liked')
        if 'liked' in data and not isinstance(desired, bool):
            return app.jsonify({'error': 'liked must be a boolean'}), 400
        if desired is None:
            # Retain toggle compatibility for older clients. Hold the chosen
            # target fixed across conditional-write retries.
            desired = user_id not in app.json.loads(metadata.get('likedBy') or '[]')

        def like_updates(current):
            liked_by = app.json.loads(current.get('likedBy') or '[]')
            liked_by = [value for value in liked_by if value != user_id]
            if desired:
                liked_by.append(user_id)
            return {'likes': len(liked_by), 'likedBy': app.json.dumps(liked_by)}

        saved = app._update_metadata_entity_fields(user_id, safe_name, {}, derive_updates=like_updates)
        if saved is None:
            return app.jsonify({'error': 'Could not save like', 'code': 'metadata_write_failed'}), 503
        liked_by = app.json.loads(saved.get('likedBy') or '[]')

        return app.jsonify({
            'success': True,
            'filename': filename,
            'likes': len(liked_by),
            'liked': user_id in liked_by,
        })
    except Exception as e:
        app.app.logger.exception('toggle_like_photo failed')
        return app.jsonify({'error': 'Internal server error'}), 500

@photos_bp.route('/photos/<filename>/rotation', methods=['POST'])
@photos_bp.route('/photos/<filename>/rotation/', methods=['POST'])
@photos_bp.route('/api/photos/<filename>/rotation', methods=['POST'])
@photos_bp.route('/api/photos/<filename>/rotation/', methods=['POST'])
def set_photo_rotation(filename: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    rotation = app._normalize_rotation(data.get('rotation', 0))

    try:
        safe_name = app._validate_media_filename(filename)
        if not safe_name:
            return app.jsonify({'error': 'Invalid filename'}), 400
        metadata = app._get_metadata_entity(user_id, safe_name)
        if not metadata:
            return app.jsonify({'error': 'Not found'}), 404
        previous_rotation = app._normalize_rotation(metadata.get('rotation', 0))
        updates = {'rotation': rotation}
        if rotation != previous_rotation:
            updates['thumbnail_status'] = 'pending'
        saved = app._update_metadata_entity_fields(user_id, safe_name, {
            **updates,
        })
        if saved is None:
            return app.jsonify({'error': 'Could not save rotation', 'code': 'metadata_write_failed'}), 503
        return app.jsonify({'success': True, 'filename': filename, 'rotation': saved['rotation']})
    except Exception as e:
        app.app.logger.exception('set_photo_rotation failed')
        return app.jsonify({'error': 'Internal server error'}), 500

@photos_bp.route('/photos/<filename>/metadata', methods=['GET'])
@photos_bp.route('/photos/<filename>/metadata/', methods=['GET'])
@photos_bp.route('/api/photos/<filename>/metadata', methods=['GET'])
@photos_bp.route('/api/photos/<filename>/metadata/', methods=['GET'])
def get_photo_metadata(filename: str):
    user_id, error = app._require_user_id()
    if error:
        return error

    try:
        safe_name = app._validate_media_filename(filename)
        if not safe_name:
            return app.jsonify({'error': 'Invalid filename'}), 400
        metadata = app._get_metadata_entity(user_id, safe_name)
        if not metadata:
            return app.jsonify({'error': 'Not found'}), 404
        liked_by = app.json.loads(metadata.get('likedBy', '[]'))
        exif_data = app.parse_exif_data(metadata.get('exifData', '{}'))
        resolution = app._resolution_from_exif(exif_data)
        if (not resolution['width'] or not resolution['height']) and not app.is_video_file(safe_name):
            # Not every camera/re-encoder writes EXIF dimension tags. This
            # endpoint is only called once per photo when the info panel is
            # opened (not in bulk listing), so a lazy header-only image read
            # is an acceptable fallback cost here where it wouldn't be in the
            # main photo list endpoint.
            try:
                image_bytes = app.download_media_bytes('image', app._blob_name_from_metadata(metadata, safe_name))
                with app.Image.open(app.io.BytesIO(image_bytes)) as img:
                    resolution = {'width': img.width, 'height': img.height}
            except Exception:
                pass
        return app.jsonify({
            'filename': filename,
            'rating': metadata.get('rating', 0),
            'likes': metadata.get('likes', 0),
            'liked': user_id in liked_by,
            'tags': app.visible_tags(metadata),
            'rotation': app._normalize_rotation(metadata.get('rotation', 0)),
            # Same location/sensitive filtering as 'tags': the info panel shows both lists together.
            'objects': __import__('search_utils').strip_location_metadata_tags(
                app.parse_json_list(metadata.get('objects', '[]')), metadata),
            'ocrText': metadata.get('ocrText', ''),
            'caption': metadata.get('caption', ''),
            'exifData': exif_data,
            'exifSummary': app.exif_summary(exif_data) if exif_data else {},
            'resolution': resolution,
            # Bytes of the original, for the viewer's "IMG_1073.HEIC · 3.1 MB" line.
            'size': int(metadata.get('size')) if str(metadata.get('size') or '').isdigit() else 0,
            'faces': app.json.loads(metadata.get('faces', '[]') or '[]'),
            'faceCount': metadata.get('faceCount', 0),
            'peopleIds': app.json.loads(metadata.get('peopleIds', '[]') or '[]'),
            'location': app._location_from_metadata(metadata, exif_data),
            'uploadDate': metadata.get('uploadDate'),
        })
    except Exception as e:
        app.app.logger.exception('get_photo_metadata failed')
        return app.jsonify({'error': 'Internal server error'}), 500
