"""Blueprint: upload routes, extracted from app.py.

Auto-extracted 2026-09-15 as part of the backend modularity pass -- shared
helpers/caches/table clients stay in app.py (imported as `app` and referenced
as app.<name> throughout, matching the exact late-binding lookup semantics
the code relied on when these functions lived in app.py directly, so
test-time monkeypatching of app.<name> globals still works unchanged).
"""
from flask import Blueprint, g
from azure.core.exceptions import ResourceNotFoundError
import processing_diagnostics
import re
from upload_diagnostics import instrument_upload, timed_call, upload_count, upload_finalized, upload_results, upload_teardown

import app
from benchmark_upload import authorize_entry, validate_finalization, isolated
from upload_metadata import uploads_enabled, qualified_family, packet_blob_name, stamp_candidate, inline_max_bytes
from upload_preparation_diagnostics import record_receipt, rejection_reason, metadata_offer_reason
from wave_policy import finalization_item

upload_bp = Blueprint('upload', __name__)
upload_bp.teardown_request(upload_teardown)


@upload_bp.before_request
def share_source_reservations():
    """One index-coverage reservation per (library, index kind) for the whole request, instead of one per
    metadata write. A finalize batch makes ~100 writes; each used to open and close its own reservation on
    the library's single control row, and upload bursts (tens of concurrent requests) lost those CAS races:
    the upload failed after its row was written and the reservation stayed open for two hours of blocked
    index builds. The shared reservation is closed in teardown, when the request's writes are done."""
    from automatic_index_updates import coalesced_source_reservations
    scope = coalesced_source_reservations()
    scope.__enter__()
    g._source_reservations = scope


@upload_bp.teardown_request
def close_source_reservations(error):
    scope = g.pop('_source_reservations', None)
    if scope is None:
        return
    try:
        scope.__exit__(type(error) if error else None, error, error.__traceback__ if error else None)
    except BaseException:
        # Never turn a finished request into a failure; an unreleased reservation is reaped later.
        app.app.logger.warning('Could not close shared source reservations', exc_info=True)


def _from_row(row):
    """Keyword for a follow-up update of a row this request just wrote: its copy with the ETag of that
    write. Nothing when there is no such ETag, so the update reads the row as it always did."""
    return {'initial_entity': row} if row is not None and getattr(row, 'metadata', {}).get('etag') else {}


def attach_live_photo(user_id, final_name, metadata):
    """Attach a just-finalized Live Photo half to its other half (see live_photos.py). Never fails an upload."""
    try:
        timed_call('metadata_packet', app.attach_live_photo_after_upload, user_id, final_name, metadata)
    except Exception:
        app.app.logger.warning('Live Photo pairing failed for %s', final_name, exc_info=True)


@upload_bp.route('/upload/cleanup', methods=['POST'])
def cleanup_abandoned_uploads():
    _, library, error = app._require_owner_context(require_auth=True)
    if error:
        return error
    if app.request.content_length and app.request.content_length > 4096:
        return app.jsonify(error='Upload cleanup request is too large'), 413
    body = app.request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return app.jsonify(error='Expected a JSON object'), 400
    from azure.core.exceptions import AzureError
    from upload_cleanup import cleanup
    from upload_waves import Conflict
    try:
        result = cleanup(app, library, after=body.get('after', ''))
        response = app.jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response, 200 if result['success'] else 207
    except Conflict as error:
        return app.jsonify(error=str(error)), 409
    except ValueError as error:
        return app.jsonify(error=str(error)), 400
    except AzureError:
        app.app.logger.exception('Upload cleanup storage failure')
        return app.jsonify(error='Upload cleanup could not finish. Run it again to retry.'), 503


@upload_bp.route('/api/upload/telemetry', methods=['POST'])
@upload_bp.route('/upload/telemetry', methods=['POST'])
def upload_telemetry():
    user_id, error = app._require_user_id(require_auth=True)
    if error:
        return error
    if app.request.content_length is not None and app.request.content_length > 4096:
        return app.jsonify({'error': 'Telemetry too large'}), 413
    data = app.request.get_json(silent=True)
    if not isinstance(data, dict) or not processing_diagnostics.browser_batch(user_id, data):
        return app.jsonify({'error': 'Invalid telemetry'}), 400
    return app.jsonify({'recorded': True})


@upload_bp.route('/api/upload/transfer-heartbeat', methods=['POST'])
@upload_bp.route('/upload/transfer-heartbeat', methods=['POST'])
def upload_transfer_heartbeat():
    # A single large/slow file's direct-to-blob transfer (stageBlock loop in
    # AppServicesProvider.tsx) never otherwise touches this backend between its
    # /upload/init and /upload/finalize -- the bytes go straight to Blob Storage
    # via SAS. Without a mid-transfer ping, that gap can exceed the quiet-upload
    # detection window (IPWORK_RELEASE_IDLE_SECONDS / UPLOAD_ACTIVITY_WINDOW_SECONDS)
    # on a slow connection, wrongly releasing vision work / flushing clustering
    # buffers while the upload is still genuinely running. Deliberately minimal:
    # Library-only pings remain compatible. A waveSessionId also renews that
    # parent's lease; this never resurrects a closed or expired intake.
    user_id, error = app._require_user_id()
    if error:
        return error
    try:
        app._mark_upload_activity_heartbeat(user_id)
    except Exception:
        app.app.logger.exception('Failed to record transfer heartbeat for %s', user_id)
    data=app.request.get_json(silent=True) or {}
    session=data.get('waveSessionId') if isinstance(data,dict) else None
    if session:
        from upload_waves import ShadowWaves, Conflict
        from wave_policy import owned
        from upload_session_lease import renew
        # Resolve the authenticated library, never trust a library from JSON.
        _,library,error=app._require_library_context(require_auth=True)
        if error:return error
        if owned(app.jobs_table_client,library):
            try:
                parent=renew(ShadowWaves(app.jobs_table_client,library),session)
                return app.jsonify(dict(recorded=True,sessionId=session,
                    leaseActive=parent['leaseActive'],leaseExpiresAt=parent.get('leaseExpiresAt',0),serverNow=app.time.time()))
            except (ValueError,KeyError):
                return app.jsonify({'error':'Invalid upload session'}),400
            except Conflict as error:
                return app.jsonify({'error':str(error)}),409
            except ResourceNotFoundError:
                return app.jsonify({'error':'Upload session not found'}),404
    return app.jsonify({'recorded': True})


@upload_bp.route('/upload/benchmark/config', methods=['GET'])
def benchmark_config():
    import os
    account_id, library_id, error = app._require_library_context(require_auth=True)
    if error:
        return error
    payload, error = app._resolve_session_payload(True)
    allowed = os.getenv('BENCHMARK_UPLOAD_EMAIL', '').strip().lower()
    if error or not allowed or str((payload or {}).get('email') or '').lower() != allowed:
        return app.jsonify({'error': 'Benchmark is disabled for this account'}), 403
    return app.jsonify({'enabled': True, 'processingIsolation': 'persistent', 'directPreview': True,
                        'accountId': account_id, 'libraryId': library_id, 'storageAccount': app.account_name})


@upload_bp.route('/upload/benchmark/verify', methods=['POST'])
def benchmark_verify():
    import storage_utils
    from benchmark_upload import verify_jpeg
    _, user_id, error = app._require_library_context(require_auth=True)
    if error:
        return error
    files = (app.request.get_json(silent=True) or {}).get('files')
    if not isinstance(files, list) or not 0 < len(files) <= app.MAX_INIT_BATCH_FILES:
        return app.jsonify({'error': 'Expected 1-20 benchmark files'}), 400
    results = []
    for index, entry in enumerate(files):
        try:
            filename = app._validate_media_filename(entry.get('filename', ''))
            if not filename or not authorize_entry(app, entry, filename):
                raise ValueError('Expected benchmark filename')
            validate_finalization(app, user_id, entry, filename)
            row = app.metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
            physical = row['anonymousImageId']
            props = storage_utils.get_media_properties('image', physical)
            if int(props['size']) != int(entry['totalSize']):
                raise ValueError('Original byte size does not match')
            expected = entry.get('expectedDerivatives') or {}
            assets = {'originalBytes': int(props['size'])}
            for kind, name, edge, cap in [('preview', f'preview/{physical}.jpg', 2048, 1_500_000),
                                         ('thumbnail', physical, 120, 512_000)]:
                if expected.get(kind):
                    size = verify_jpeg(storage_utils, name, byte_cap=cap, edge_cap=edge)
                    if size != int(expected[kind]) or row.get(f'{kind}_status') != 'done':
                        raise ValueError(f'{kind} finalization did not match the uploaded JPEG')
                    assets[f'{kind}Bytes'] = size
            excluded = all(row.get(f'{step}_status') == 'skipped' for step in ['exif', 'ocr', 'face', 'ai_vision', 'map_detection', 'verify'])
            if not isolated(row) or not excluded or app._ipwork_sweep_eligible_steps(row):
                raise ValueError('Processing isolation verification failed')
            results.append({'index': index, 'filename': filename, 'verified': True, 'processingIsolated': True, **assets})
        except Exception as exc:
            app.app.logger.warning('Benchmark verification failed for item %s: %s', index, type(exc).__name__)
            results.append({'index': index, 'verified': False, 'error': 'Asset or isolation verification failed'})
    return app.jsonify({'results': results})

@upload_bp.route('/health', methods=['GET'])
def health_check():
    return app.jsonify({
        'status': 'healthy',
        'service': 'photo-store-upload',
        'storage_account': app.account_name,
        'uses_managed_identity': app.credential is not None,
    })


def _invalid_filename_error(raw_filename) -> dict:
    """A safe name with a type the server never accepts (e.g. Apple Photos'
    .aae edit sidecars) gets a code the browser treats as permanent, so it
    drops the file instead of failing and retrying it."""
    name = str(raw_filename or '').strip()
    if app._is_safe_path_segment(name) and not app.allowed_file(name):
        return {'error': 'Unsupported file type', 'code': 'unsupported_file_type'}
    return {'error': 'Invalid filename'}


@upload_bp.route('/upload/init', methods=['POST'])
@upload_bp.route('/upload/init/', methods=['POST'])
@upload_bp.route('/api/upload/init', methods=['POST'])
@upload_bp.route('/api/upload/init/', methods=['POST'])
@instrument_upload('/upload/init')
def init_upload():
    user_id, error = timed_call('initialization', app._require_user_id)
    if error:
        return error
    blocked = timed_call('initialization', app._library_cleanup_block_reason, user_id)
    if blocked:
        return app.jsonify({'error': blocked, 'code': 'cleanup_in_progress'}), 409
    try:
        timed_call('enqueues', app._mark_upload_activity_heartbeat, user_id)
    except Exception:
        app.app.logger.exception('Failed to record upload activity heartbeat for %s', user_id)
    data = timed_call('initialization', app.request.get_json, silent=True) or {}
    upload_count('files', 1)
    filename = app._validate_media_filename(data.get('filename', ''))
    total_size = int(data.get('totalSize', 0))
    expected_hash = (data.get('sha256') or '').strip()

    if not filename:
        return app.jsonify(_invalid_filename_error(data.get('filename', ''))), 400
    if total_size <= 0:
        return app.jsonify({'error': 'Invalid totalSize'}), 400
    if total_size > app.MAX_UPLOAD_FILE_BYTES:
        return app.jsonify({'error': 'File exceeds upload limit'}), 413

    processing_diagnostics.activity(user_id, [data], app.is_video_file, phase='init')

    try:
        benchmark_fields = authorize_entry(app, data, filename)
    except (ValueError, PermissionError) as exc:
        return app.jsonify({'error': str(exc)}), 403

    upload_id = app.secure_filename(str(data.get('uploadId') or '')) or str(app.uuid.uuid4())
    direct = bool(data.get('directToBlob'))
    is_fresh_upload = not data.get('uploadId')
    if benchmark_fields and (not direct or not is_fresh_upload):
        return app.jsonify({'error': 'Benchmark requires a fresh direct upload'}), 400
    live_admission=getattr(g,'wave_upload',None) is not None
    if live_admission and not direct:return app.jsonify(error='Live uploads require direct storage transfer'),409
    if is_fresh_upload and not live_admission:
        try:
            timed_call('cleanup', app._cleanup_failed_upload, user_id, filename)
        except Exception:
            pass
    if (not is_fresh_upload and expected_hash and app.hash_index_table_client is not None
            and app.metadata_table_client is not None):
        # A resume after a finalize that stored the photo but never reached the
        # browser (503, lost reply). Reserving again would put a fresh pending
        # blob on the finished photo's row and send the browser to stage into
        # it; answer with the stored photo so the browser settles it as done.
        from upload_wave_shadow import stored_filename_lookup
        stored = timed_call('dedup', lambda: stored_filename_lookup(
            app.hash_index_table_client, app.metadata_table_client, user_id)(expected_hash))
        if stored:
            return app.jsonify({
                'alreadyStored': True,
                'uploadId': upload_id,
                'filename': stored,
                'originalFilename': filename,
                'duplicates': [{'filename': stored, 'type': 'exact', 'hash': expected_hash}],
                'totalSize': total_size,
            })

    # Reserve the anonymous blob name the browser will upload to. Persisted on the
    # metadata row (durable + replica-safe) and REUSED on a resumed /upload/init so
    # the browser keeps staging blocks to the same blob — a fresh UUID per call
    # would orphan already-staged blocks (InvalidBlockList) and break retry/resume.
    anonymous_blob_name = None
    if direct and (is_fresh_upload or live_admission):
        # Fast path for the common case (new upload, direct-to-blob): one read
        # + one write against the metadata row instead of reset_received_ranges
        # and reserve_pending_anonymous_blob each separately re-reading and
        # re-writing it (was 2 reads + 2 writes here alone).
        try:
            anonymous_blob_name = timed_call('tracking', app.reset_upload_tracking_and_reserve_blob,
                user_id, filename, total_size, expected_hash or None,
                initial_metadata=benchmark_fields or None,
            )
        except Exception:
            if live_admission:return app.jsonify(error='Live upload reservation requires retry'),503
            app.app.logger.debug('Failed to reset tracking / reserve anonymous blob name for %s', filename)
    else:
        if is_fresh_upload:
            try:
                timed_call('tracking', app.reset_received_ranges, user_id, filename, total_size, expected_hash or None)
            except Exception:
                pass
        if direct:
            try:
                anonymous_blob_name = timed_call('tracking', app.reserve_pending_anonymous_blob, user_id, filename, expected_hash or None)
            except Exception:
                app.app.logger.exception('Failed to reserve anonymous blob name for %s', filename)
                return app.jsonify({'error': 'Upload reservation failed'}), 503

    blob_url = None
    expires_at = None
    if benchmark_fields and not anonymous_blob_name:
        return app.jsonify({'error': 'Isolated upload reservation failed'}), 503
    if direct:
        try:
            # Use anonymous_blob_name for the SAS URL if available
            blob_url, expires_at = timed_call('sas_creation', app._create_direct_upload_blob_url, anonymous_blob_name or filename)
        except Exception as exc:
            app.app.logger.exception('Failed to create direct upload SAS for %s', filename)
            return app.jsonify({'error': 'Direct upload is not configured'}), 503
    thumbnail_blob_url = None
    thumbnail_sas_expires_at = None
    try:
        # Mint the thumbnail SAS under the same anonymous blob name as the image so
        # the browser's direct thumbnail upload also lands on the anonymized blob.
        thumbnail_blob_url, thumbnail_sas_expires_at = timed_call('sas_creation', app._create_direct_thumbnail_upload_blob_url, anonymous_blob_name or filename)
    except Exception:
        pass
    preview_blob_url = None
    if data.get('includePreview') and direct:
        preview_blob_url, _ = timed_call('sas_creation', app._create_direct_thumbnail_upload_blob_url, f'preview/{anonymous_blob_name or filename}.jpg')
    derivative_id = None
    final = _direct_derivative_targets(user_id, anonymous_blob_name, filename, bool(data.get('includePreview') and direct), benchmark_fields) if direct else None
    if final:
        derivative_id = final['derivativeId']
        thumbnail_blob_url, thumbnail_sas_expires_at, preview_blob_url = final['thumbnailBlobUrl'], final['thumbnailSasExpiresAt'], final['previewBlobUrl']
    grid_blob_url = _grid_tile_target(anonymous_blob_name, filename, bool(data.get('includePreview') and direct), benchmark_fields)
    metadata_blob_url = None
    if data.get('includeMetadata') and direct and anonymous_blob_name and uploads_enabled(filename) and qualified_family(filename):
        try:
            metadata_blob_url, _ = timed_call('sas_creation', app._create_direct_thumbnail_upload_blob_url, packet_blob_name(anonymous_blob_name))
        except Exception:
            app.app.logger.debug('Metadata sidecar SAS unavailable')
    return app.jsonify({
        'uploadId': upload_id,
        'uploadUrl': f'/upload/{upload_id}?filename={filename}',
        'blobUrl': blob_url,
        'thumbnailBlobUrl': thumbnail_blob_url,
        'previewBlobUrl': preview_blob_url,
        'derivativeId': derivative_id,
        'gridBlobUrl': grid_blob_url,
        'metadataBlobUrl': metadata_blob_url,
        'metadataInlineMaxBytes': inline_max_bytes(filename),
        'metadataPreparationReason': metadata_offer_reason(data.get('includeMetadata') and direct, anonymous_blob_name, filename, metadata_blob_url),
        'uploadPreparationEnabled': bool(anonymous_blob_name and uploads_enabled(filename)),
        'processingIsolated': bool(benchmark_fields),
        'blobName': anonymous_blob_name or filename,
        'originalFilename': filename,
        'sasExpiresAt': expires_at,
        'thumbnailSasExpiresAt': thumbnail_sas_expires_at,
        'totalSize': total_size,
    })

@upload_bp.route('/upload/init-batch', methods=['POST'])
@upload_bp.route('/upload/init-batch/', methods=['POST'])
@upload_bp.route('/api/upload/init-batch', methods=['POST'])
@upload_bp.route('/api/upload/init-batch/', methods=['POST'])
@instrument_upload('/upload/init-batch')
def init_upload_batch():
    """Batched /upload/init for a chunk of new (non-resumed) direct-to-blob
    uploads: one Azure Table query + one transactional batch write for the
    whole chunk, instead of a read + write PER FILE (see
    reset_upload_tracking_and_reserve_blobs_batch). Meant to be called once
    per ~10-15-file chunk from the frontend, not once per file.

    Scoped to fresh, direct-to-blob uploads only -- deliberately simpler than
    single-file /upload/init: no per-file _cleanup_failed_upload rare-path
    handling (re-uploading a filename that was already fully completed
    before, without deleting the old photo first, is rare enough that the
    frontend falls back to single-file /upload/init for resumes and any
    retried file anyway). Every entry must be a genuinely new upload -- pass
    a client-supplied uploadId through single-file /upload/init instead.
    """
    user_id, error = timed_call('initialization', app._require_user_id)
    if error:
        return error
    blocked = timed_call('initialization', app._library_cleanup_block_reason, user_id)
    if blocked:
        return app.jsonify({'error': blocked, 'code': 'cleanup_in_progress'}), 409
    try:
        timed_call('enqueues', app._mark_upload_activity_heartbeat, user_id)
    except Exception:
        app.app.logger.exception('Failed to record upload activity heartbeat for %s', user_id)
    data = timed_call('initialization', app.request.get_json, silent=True) or {}
    files = data.get('files')
    upload_count('files', len(files) if isinstance(files, list) else 0)
    if not isinstance(files, list) or not files:
        return app.jsonify({'error': 'files must be a non-empty list'}), 400
    if len(files) > app.MAX_INIT_BATCH_FILES:
        return app.jsonify({'error': f'Batch too large (max {app.MAX_INIT_BATCH_FILES} files)'}), 400

    processing_diagnostics.activity(user_id, files, app.is_video_file, phase='init')

    parsed = []
    for idx, item in enumerate(files):
        if not isinstance(item, dict):
            parsed.append({'index': idx, 'error': 'Invalid file entry'})
            continue
        filename = app._validate_media_filename(item.get('filename', ''))
        total_size = int(item.get('totalSize', 0) or 0)
        expected_hash = str(item.get('sha256') or '').strip()
        if not filename:
            parsed.append({'index': idx, **_invalid_filename_error(item.get('filename', ''))})
            continue
        if total_size <= 0 or total_size > app.MAX_UPLOAD_FILE_BYTES:
            parsed.append({'index': idx, 'filename': filename, 'error': 'Invalid totalSize'})
            continue
        try:
            benchmark_fields = authorize_entry(app, item, filename)
        except (ValueError, PermissionError) as exc:
            parsed.append({'index': idx, 'filename': filename, 'error': str(exc)})
            continue
        parsed.append({
            'index': idx,
            'filename': filename,
            'total_size': total_size,
            'expected_hash': expected_hash,
            'upload_id': str(app.uuid.uuid4()),
            'benchmark_fields': benchmark_fields,
            'include_preview': bool(item.get('includePreview')),
            'include_metadata': bool(item.get('includeMetadata')),
        })

    valid = [p for p in parsed if 'error' not in p]
    anonymous_blob_names: app.Dict[str, str] = {}
    if valid:
        try:
            anonymous_blob_names = timed_call('tracking', app.reset_upload_tracking_and_reserve_blobs_batch,
                user_id,
                [
                    {
                        'filename': p['filename'],
                        'total_size': p['total_size'],
                        'expected_hash': p['expected_hash'] or None,
                        'is_fresh': True,
                        'initial_metadata': p['benchmark_fields'],
                    }
                    for p in valid
                ],
            )
        except Exception:
            app.app.logger.exception('Batch upload-tracking reservation failed for %s files', len(valid))
            return app.jsonify(error='Upload reservation failed'), 503

    results = []
    for p in parsed:
        if 'error' in p:
            results.append({'index': p['index'], 'filename': p.get('filename'), 'error': p['error']})
            continue
        filename = p['filename']
        anonymous_blob_name = anonymous_blob_names.get(filename)
        if not anonymous_blob_name:
            results.append({'index': p['index'], 'filename': filename, 'error': 'Upload reservation failed'})
            continue
        try:
            blob_url, expires_at = timed_call('sas_creation', app._create_direct_upload_blob_url, anonymous_blob_name or filename)
        except Exception as exc:
            app.app.logger.exception('Direct upload blob URL creation failed')
            results.append({'index': p['index'], 'filename': filename, 'error': 'Direct upload is not configured'})
            continue
        thumbnail_blob_url = None
        thumbnail_sas_expires_at = None
        try:
            thumbnail_blob_url, thumbnail_sas_expires_at = timed_call('sas_creation', app._create_direct_thumbnail_upload_blob_url, anonymous_blob_name or filename)
        except Exception:
            pass
        preview_blob_url = None
        if p['include_preview']:
            preview_blob_url, _ = timed_call('sas_creation', app._create_direct_thumbnail_upload_blob_url, f'preview/{anonymous_blob_name or filename}.jpg')
        derivative_id = None
        final = _direct_derivative_targets(user_id, anonymous_blob_name, filename, bool(p['include_preview']), p['benchmark_fields'])
        if final:
            derivative_id = final['derivativeId']
            thumbnail_blob_url, thumbnail_sas_expires_at, preview_blob_url = final['thumbnailBlobUrl'], final['thumbnailSasExpiresAt'], final['previewBlobUrl']
        grid_blob_url = _grid_tile_target(anonymous_blob_name, filename, bool(p['include_preview']), p['benchmark_fields'])
        metadata_blob_url = None
        if p['include_metadata'] and anonymous_blob_name and uploads_enabled(filename) and qualified_family(filename):
            try:
                metadata_blob_url, _ = timed_call('sas_creation', app._create_direct_thumbnail_upload_blob_url, packet_blob_name(anonymous_blob_name))
            except Exception:
                app.app.logger.debug('Metadata sidecar SAS unavailable')
        results.append({
            'index': p['index'],
            'filename': filename,
            'uploadId': p['upload_id'],
            'uploadUrl': f"/upload/{p['upload_id']}?filename={filename}",
            'blobUrl': blob_url,
            'thumbnailBlobUrl': thumbnail_blob_url,
            'previewBlobUrl': preview_blob_url,
            'derivativeId': derivative_id,
            'gridBlobUrl': grid_blob_url,
            'metadataBlobUrl': metadata_blob_url,
            'metadataInlineMaxBytes': inline_max_bytes(filename),
            'metadataPreparationReason': metadata_offer_reason(p['include_metadata'], anonymous_blob_name, filename, metadata_blob_url),
            'uploadPreparationEnabled': bool(anonymous_blob_name and uploads_enabled(filename)),
            'processingIsolated': bool(p['benchmark_fields']),
            'blobName': anonymous_blob_name or filename,
            'originalFilename': filename,
            'sasExpiresAt': expires_at,
            'thumbnailSasExpiresAt': thumbnail_sas_expires_at,
            'totalSize': p['total_size'],
        })
    upload_results(results)
    return app.jsonify({'results': results})

def _direct_derivative_targets(user_id, physical, filename, include_preview, benchmark):
    """Create-only SAS URLs at the final derivative names, or None when the browser should use the staging names.

    Videos keep the legacy names (promote_prepared leaves video preparation to the browser) and so do isolated
    benchmark uploads, whose verification reads the legacy names.
    """
    from processing_artifacts import direct_upload_enabled, direct_id, direct_name
    if not physical or benchmark or app.is_video_file(filename) or not direct_upload_enabled():
        return None
    try:
        derivative_id = direct_id(user_id, physical)
        thumbnail_url, expires_at = app._create_final_derivative_upload_blob_url(direct_name(user_id, physical, 'thumbnail', derivative_id))
        preview_url = None
        if include_preview:
            preview_url, _ = app._create_final_derivative_upload_blob_url(direct_name(user_id, physical, 'preview', derivative_id))
    except Exception:
        app.app.logger.warning('Direct derivative SAS unavailable for %s', filename, exc_info=True)
        return None
    return {'derivativeId': derivative_id, 'thumbnailBlobUrl': thumbnail_url, 'thumbnailSasExpiresAt': expires_at,
            'previewBlobUrl': preview_url}


def _grid_tile_target(physical, filename, include_preview, benchmark):
    """Create-only SAS URL at the final grid tile name (grid_images.blob_name), or None.

    Offered only to photos whose browser also makes a preview, and never for videos (no preview, so the server
    job leaves them alone too) or isolated benchmark uploads. Finalize verifies the blob before stamping
    gridImage; a photo whose tile never arrives keeps the clustering worker's grid_images job as the fallback.
    """
    import grid_images
    if (not physical or not include_preview or benchmark or app.is_video_file(filename)
            or not grid_images.enabled() or not grid_images.browser_tile_enabled()):
        return None
    try:
        return app._create_final_derivative_upload_blob_url(grid_images.blob_name(physical))[0]
    except Exception:
        app.app.logger.warning('Grid tile SAS unavailable for %s', filename, exc_info=True)
        return None


@upload_bp.route('/upload/known-hashes', methods=['GET'])
@upload_bp.route('/upload/known-hashes/', methods=['GET'])
@upload_bp.route('/api/upload/known-hashes', methods=['GET'])
@upload_bp.route('/api/upload/known-hashes/', methods=['GET'])
def get_known_upload_hashes():
    """Serve a prebuilt compressed snapshot; never scan the library inline."""
    _, user_id, error = app._require_library_context()
    if error:
        return error
    from upload_hash_snapshot import read_snapshot
    payload, manifest, refresh = read_snapshot(user_id)
    if refresh:
        app.enqueue_index_build(user_id, reason='upload-hash-snapshot', scope='dedup', coalesce=False)
    if payload is None:
        response = app.jsonify({'hashes': {}, 'available': False})
    else:
        response = app.Response(payload, mimetype='application/json')
        response.headers['Content-Encoding'] = 'gzip'
        response.headers['X-Upload-Hash-Count'] = str(manifest['rows'])
    response.headers['Cache-Control'] = 'private, no-store'
    return response


KNOWN_HASH_CHECK_MAX = 500


@upload_bp.route('/upload/known-hashes/check', methods=['POST'])
@upload_bp.route('/api/upload/known-hashes/check', methods=['POST'])
def check_known_upload_hashes():
    """Which of these hashes does the library already hold as a live photo?

    The snapshot behind GET /upload/known-hashes cannot rebuild while an
    upload wave is open, so a re-upload of photos finalized meanwhile would
    send every byte. Point lookups need no snapshot. Best effort: a hash that
    cannot be read is left out, and finalize-time detection stays authoritative.
    """
    _, user_id, error = app._require_library_context()
    if error:
        return error
    hashes = (app.request.get_json(silent=True) or {}).get('hashes')
    if (not isinstance(hashes, list) or len(hashes) > KNOWN_HASH_CHECK_MAX
            or not all(isinstance(h, str) and 0 < len(h) <= 128 for h in hashes)):
        return app.jsonify({'error': f'hashes must be a list of at most {KNOWN_HASH_CHECK_MAX} strings'}), 400
    if app.hash_index_table_client is None or app.metadata_table_client is None:
        return app.jsonify({'known': {}, 'available': False})
    from concurrent.futures import ThreadPoolExecutor
    from upload_wave_shadow import stored_filename_lookup
    find = stored_filename_lookup(app.hash_index_table_client, app.metadata_table_client, user_id)

    def lookup(sha):
        try:
            return sha, find(sha)
        except Exception:
            return sha, ''
    unique = list(dict.fromkeys(hashes))
    with ThreadPoolExecutor(max_workers=16) as pool:
        found = {sha: name for sha, name in pool.map(lookup, unique) if name}
    return app.jsonify({'known': found, 'available': True})


@upload_bp.route('/upload/known-hashes/refresh', methods=['POST'])
@upload_bp.route('/api/upload/known-hashes/refresh', methods=['POST'])
def refresh_known_upload_hashes():
    """Upload end signals queue dedup only, without waiting for the build."""
    _, user_id, error = app._require_library_context()
    if error:
        return error
    body = app.request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return app.jsonify({'error': 'Invalid upload end reason'}), 400
    reason = body.get('reason')
    if reason not in ('completed', 'stopped', 'failed', 'interrupted', 'discarded'):
        return app.jsonify({'error': 'Invalid upload end reason'}), 400
    status = app.enqueue_index_build(user_id, reason=f'upload-{reason}', scope='dedup', coalesce=False)
    app.enqueue_ipwork_release(user_id, f'upload-{reason}')
    return app.jsonify({'status': status}), 503 if status == 'unavailable' else 202


def _queue_idle_hash_refresh(user_id):
    try:
        app.enqueue_index_build(user_id, reason='upload-quiet', scope='dedup-idle', coalesce=False)
    except Exception:
        app.app.logger.exception('Could not schedule upload hash refresh for %s', user_id)
    app._queue_ipwork_release_check(user_id)


@upload_bp.route('/upload/finalize', methods=['POST'])
@upload_bp.route('/upload/finalize/', methods=['POST'])
@upload_bp.route('/api/upload/finalize', methods=['POST'])
@upload_bp.route('/api/upload/finalize/', methods=['POST'])
@instrument_upload('/upload/finalize')
def finalize_direct_upload():
    account_id, user_id, error = timed_call('initialization', app._require_library_context)
    if error:
        return error
    blocked = timed_call('initialization', app._library_cleanup_block_reason, user_id)
    if blocked:
        return app.jsonify({'error': blocked, 'code': 'cleanup_in_progress'}), 409
    data = timed_call('initialization', app.request.get_json, silent=True) or {}
    upload_count('files', 1)
    filename = app._validate_media_filename(data.get('filename', ''))
    total_size = int(data.get('totalSize', 0) or 0)
    content_type = str(data.get('contentType') or 'application/octet-stream')
    if not filename:
        return app.jsonify({'error': 'Invalid filename'}), 400
    if total_size <= 0 or total_size > app.MAX_UPLOAD_FILE_BYTES:
        return app.jsonify({'error': 'Invalid totalSize'}), 400
    from routes.upload_wave_live import finalized_replay
    replay=finalized_replay(data)
    if replay is not None:
        return app.jsonify(dict(replay))
    if app.is_video_file(filename) and not re.fullmatch(r'[a-f0-9]{64}', str(data.get('sha256') or '')):
        return app.jsonify({'error': 'Video uploads require a client SHA-256'}), 400

    try:
        validate_finalization(app, user_id, data, filename)
    except (ValueError, PermissionError) as exc:
        return app.jsonify({'error': str(exc)}), 403

    # Prefer the blob name the browser itself got back from /upload/init and
    # actually staged its blocks against, over re-deriving it from the shared
    # (user, filename) metadata row: when several files share an original
    # filename (e.g. many photos named "Ip_image.jpeg"), every one of their
    # /upload/init calls reserves its OWN blob but writes it onto that same
    # row -- renaming apart into distinct rows only happens later, inside
    # finalize_uploaded_file below. Re-deriving from the row here would pick
    # up whichever file's init call happened to run last, not necessarily
    # this one, causing spurious "Uploaded blob not found"/"size mismatch"
    # for files that lose that race. Falls back to the row lookup for
    # sessions that predate this field (durable + replica-safe, so it still
    # works even when finalize lands on a different replica than init).
    anonymous_blob_name = app._owned_client_blob_name(data.get('blobName'), user_id) or timed_call('name_resolution', app.read_pending_anonymous_blob, user_id, filename)
    blob_to_check = anonymous_blob_name or filename

    try:
        props = timed_call('blob_check', lambda: app.blob_service_client.get_blob_client(container=app.BLOB_IMAGE_CONTAINER, blob=blob_to_check).get_blob_properties())
        if int(getattr(props, 'size', 0) or 0) != total_size:
            return app.jsonify({'error': 'Uploaded blob size mismatch'}), 409
    except Exception as exc:
        app.app.logger.exception('Uploaded blob property check failed')
        return app.jsonify({'error': 'Uploaded blob not found'}), 404

    try:
        duplicates, final_name = timed_call('finalize_metadata', app.finalize_uploaded_file,
            user_id,
            filename,
            content_type,
            client_processing=data.get('clientProcessing'),
            client_processing_report=data.get('clientProcessingReport'),
            client_asset_id=str(data.get('clientAssetId') or data.get('uploadId') or ''),
            client_sha256=str(data.get('sha256') or ''),
            anonymous_blob_name=anonymous_blob_name,
        )
    except Exception as exc:
        app.app.logger.exception('Direct upload finalization failed for %s', filename)
        return app.jsonify({'error': 'Upload finalization failed'}), 500
    if duplicates:
        # finalize_uploaded_file intentionally leaves the canonical source
        # untouched. Remove this request's staged blob/tracking row now that
        # the duplicate is durably identified.
        timed_call('cleanup', app._cleanup_failed_upload, user_id, filename,
                   str(data.get('uploadId') or ''))
    # finalize_uploaded_file writes metadata via storage_utils (bypassing
    # _update_metadata_entity_fields), so drop the scan cache explicitly: the
    # gallery refetches right after an upload and must see the new photo.
    app._invalidate_metadata_scan_cache(user_id)
    # Persist the blob size (validated above) and the adding account in one write:
    # the size lets the gallery listing skip a per-photo blob HEAD, and uploadedBy
    # attributes the photo to the library member who added it.
    metadata = None
    try:
        if duplicates:
            metadata = timed_call('metadata_read', app.metadata_table_client.get_entity,
                                  partition_key=user_id, row_key=final_name)
        else:
            # uploadedAt dates the upload for the library's monthly cost estimate.
            finalize_updates: app.Dict[str, object] = {'size': total_size, 'uploadedAt': app.cost_estimate.now_iso()}
            finalize_updates.update(processing_diagnostics.upload_fields(data))
            if account_id:
                finalize_updates['uploadedBy'] = account_id
            client_last_modified_iso = app.epoch_millis_to_iso(data.get('clientLastModified'))
            if client_last_modified_iso:
                finalize_updates['clientLastModified'] = client_last_modified_iso
            metadata = timed_call('metadata_stamp', app._update_metadata_entity_fields, user_id, final_name, finalize_updates)
    except Exception:
        app.app.logger.debug('Could not stamp finalize metadata for %s', final_name)
    try:
        if metadata is None:
            metadata = timed_call('metadata_read', app.metadata_table_client.get_entity, partition_key=user_id, row_key=final_name)
        if metadata.get('upload_sha256_expected') and metadata.get('upload_sha256_match') is False:
            return app.jsonify({
                'error': 'Upload hash mismatch',
                'filename': final_name,
                'uploadSha256Match': metadata.get('upload_sha256_match'),
            }), 422
    except Exception:
        pass
    processing_rejection = None
    if not duplicates and (data.get('clientProcessing') or data.get('clientProcessingReport')):
        try:
            metadata = timed_call('client_processing', app.apply_client_processing_results_for_file,
                user_id,
                final_name,
                client_processing=data.get('clientProcessing'),
                client_processing_report=data.get('clientProcessingReport'),
                client_asset_id=str(data.get('clientAssetId') or data.get('uploadId') or ''),
            )
        except Exception as exc:
            processing_rejection = rejection_reason(exc, domain='processing')
            app.app.logger.exception('Inline client processing update failed for %s', final_name)
    try:
        metadata = metadata or timed_call('metadata_read', app.metadata_table_client.get_entity, partition_key=user_id, row_key=final_name)
    except Exception:
        pass
    packet_accepted = False
    packet_rejection = 'backend_disabled' if not uploads_enabled(final_name) else 'processing_isolated' if isolated(metadata) else None
    if not duplicates and not isolated(metadata) and data.get('clientMetadata'):
        try:
            timed_call('metadata_packet', stamp_candidate, app, user_id, final_name, data['clientMetadata'],
                       anonymous_blob_name, total_size, str(data.get('sha256') or ''))
            if app.is_video_file(final_name):
                from video_metadata import apply_browser_video_metadata
                metadata = timed_call('metadata_packet', apply_browser_video_metadata, app, user_id, final_name,
                                      str(data.get('clientAssetId') or data.get('uploadId') or ''))
            packet_accepted = uploads_enabled(final_name)
        except Exception as exc:
            packet_rejection = rejection_reason(exc)
            app.app.logger.info('Metadata sidecar rejected for %s; original fallback=%s', final_name, not app.is_video_file(final_name))
    record_receipt(app, user_id, final_name, data, packet_accepted=packet_accepted,
                   packet_rejection=packet_rejection, processing_rejection=processing_rejection, duplicate=bool(duplicates))
    if not duplicates:
        attach_live_photo(user_id, final_name, metadata)
        try:
            timed_call('enqueues', processing_diagnostics.queued_call, app._queue_upload_processing, user_id, final_name, data)
        except Exception:
            app.app.logger.exception('Failed to queue post-finalize processing for %s', final_name)
    try:
        timed_call('enqueues', app._mark_fresh_upload_activity, user_id)
    except Exception:
        app.app.logger.exception('Failed to record fresh upload activity for %s', user_id)
    try:
        timed_call('enqueues', app._mark_upload_activity_heartbeat, user_id)
    except Exception:
        app.app.logger.exception('Failed to record upload activity heartbeat for %s', user_id)
    if not duplicates:
        try:
            timed_call('enqueues', app._queue_people_clustering_after_face_processing, user_id, final_name, metadata)
        except Exception:
            app.app.logger.exception('Failed to auto-queue clustering for %s', final_name)
    upload_finalized(total_size)
    processing_diagnostics.upload_event(user_id, final_name, data, size=total_size,
                                       duplicate=bool(duplicates), video=app.is_video_file(final_name))
    _queue_idle_hash_refresh(user_id)
    return app.jsonify({
        'uploadId': data.get('uploadId') or '',
        'filename': final_name,
        'bytesReceived': total_size,
        'totalSize': total_size,
        'complete': True,
        'duplicates': duplicates,
        'clientProcessingLateResultWaitSeconds': 0,
        'processingIsolated': isolated(metadata),
    })

@upload_bp.route('/upload/finalize-batch', methods=['POST'])
@upload_bp.route('/upload/finalize-batch/', methods=['POST'])
@upload_bp.route('/api/upload/finalize-batch', methods=['POST'])
@upload_bp.route('/api/upload/finalize-batch/', methods=['POST'])
@instrument_upload('/upload/finalize-batch')
def finalize_upload_batch():
    """Batched /upload/finalize for a chunk of just-committed direct-to-blob
    uploads -- same reasoning as /upload/init-batch
    (reset_upload_tracking_and_reserve_blobs_batch), applied to finalize.

    Each individual finalize_uploaded_file call is inherently slow (dedup
    check, metadata write, queue enqueue -- tens of seconds under load,
    see docs/ipworker-architecture.md-adjacent upload-speed investigation),
    and one HTTP request per file meant one gunicorn thread held for that
    whole duration per file. Under concurrent load this both exhausted the
    fleet's thread pool (requests queueing behind each other) and put
    multiple finalize calls in real Python-level GIL contention with each
    other (each concurrently executing real work, not just waiting on I/O).
    Looping sequentially through a chunk on ONE thread inside ONE request
    fixes both: one thread instead of N, and no concurrent execution within
    this chunk to contend over. finalize_uploaded_file itself is untouched --
    this only changes how many HTTP requests/threads are spent invoking it,
    not what it does per file.

    Every entry must be a genuinely new (non-resumed) direct-to-blob upload,
    same restriction as /upload/init-batch -- a resumed upload still uses
    single-file /upload/finalize.
    """
    account_id, user_id, error = timed_call('initialization', app._require_library_context)
    if error:
        return error
    blocked = timed_call('initialization', app._library_cleanup_block_reason, user_id)
    if blocked:
        return app.jsonify({'error': blocked, 'code': 'cleanup_in_progress'}), 409
    data = timed_call('initialization', app.request.get_json, silent=True) or {}
    files = data.get('files')
    upload_count('files', len(files) if isinstance(files, list) else 0)
    if not isinstance(files, list) or not files:
        return app.jsonify({'error': 'files must be a non-empty list'}), 400
    if len(files) > app.MAX_INIT_BATCH_FILES:
        return app.jsonify({'error': f'Batch too large (max {app.MAX_INIT_BATCH_FILES} files)'}), 400

    processing_diagnostics.activity(user_id, files, app.is_video_file, phase='finalize')

    try:
        timed_call('enqueues', app._mark_fresh_upload_activity, user_id)
    except Exception:
        app.app.logger.exception('Failed to record fresh upload activity for %s', user_id)
    try:
        timed_call('enqueues', app._mark_upload_activity_heartbeat, user_id)
    except Exception:
        app.app.logger.exception('Failed to record upload activity heartbeat for %s', user_id)

    results = []
    for idx, item in enumerate(files):
        if not isinstance(item, dict):
            results.append({'index': idx, 'error': 'Invalid file entry'})
            continue
        filename = app._validate_media_filename(item.get('filename', ''))
        total_size = int(item.get('totalSize', 0) or 0)
        content_type = str(item.get('contentType') or 'application/octet-stream')
        if not filename:
            results.append({'index': idx, 'error': 'Invalid filename'})
            continue
        if total_size <= 0 or total_size > app.MAX_UPLOAD_FILE_BYTES:
            results.append({'index': idx, 'filename': filename, 'error': 'Invalid totalSize'})
            continue
        from routes.upload_wave_live import finalized_replay
        replay=finalized_replay(item)
        if replay is not None:
            results.append(dict(replay,index=idx))
            continue
        if app.is_video_file(filename) and not re.fullmatch(r'[a-f0-9]{64}', str(item.get('sha256') or '')):
            results.append({'index': idx, 'filename': filename, 'error': 'Video uploads require a client SHA-256'})
            continue

        try:
            validate_finalization(app, user_id, item, filename)
        except (ValueError, PermissionError) as exc:
            results.append({'index': idx, 'filename': filename, 'error': str(exc)})
            continue

        # See the matching comment in finalize_direct_upload above -- same
        # same-filename-collision race, same fix.
        anonymous_blob_name = app._owned_client_blob_name(item.get('blobName'), user_id) or timed_call('name_resolution', app.read_pending_anonymous_blob, user_id, filename)
        blob_to_check = anonymous_blob_name or filename
        try:
            props = timed_call('blob_check', lambda: app.blob_service_client.get_blob_client(container=app.BLOB_IMAGE_CONTAINER, blob=blob_to_check).get_blob_properties())
            if int(getattr(props, 'size', 0) or 0) != total_size:
                results.append({'index': idx, 'filename': filename, 'error': 'Uploaded blob size mismatch'})
                continue
        except Exception as exc:
            app.app.logger.exception('Batch upload blob property check failed')
            results.append({'index': idx, 'filename': filename, 'error': 'Uploaded blob not found'})
            continue

        finalize_updates: app.Dict[str, object] = {'size': total_size, 'uploadedAt': app.cost_estimate.now_iso()}
        finalize_updates.update(processing_diagnostics.upload_fields(item))
        if account_id:
            finalize_updates['uploadedBy'] = account_id
        client_last_modified_iso = app.epoch_millis_to_iso(item.get('clientLastModified'))
        if client_last_modified_iso:
            finalize_updates['clientLastModified'] = client_last_modified_iso
        # Under wave admission these fields go into the row's creating write; otherwise they are
        # stamped by an update right after it, as before.
        from wave_policy import finalization_active
        folded = finalization_active()
        try:
            # This call writes one source. Checking every other reservation on
            # each internal write fence made a batch's storage reads quadratic.
            # The row as finalize wrote it, with that write's ETag: each later update of this row below
            # starts from it instead of reading the row again.
            written_row = []
            with finalization_item(item.get('waveSessionId'), item.get('waveItemId')):
                duplicates, final_name = timed_call('finalize_metadata', app.finalize_uploaded_file,
                    user_id,
                    filename,
                    content_type,
                    client_processing=item.get('clientProcessing'),
                    client_processing_report=item.get('clientProcessingReport'),
                    client_asset_id=str(item.get('clientAssetId') or item.get('uploadId') or ''),
                    client_sha256=str(item.get('sha256') or ''),
                    anonymous_blob_name=anonymous_blob_name,
                    row_out=written_row,
                    **({'extra_fields': finalize_updates} if folded else {}),
                )
        except Exception as exc:
            app.app.logger.exception('Batch finalize failed for %s', filename)
            results.append({'index': idx, 'filename': filename, 'error': 'Upload finalization failed'})
            continue
        if duplicates:
            timed_call('cleanup', app._cleanup_failed_upload, user_id, filename,
                       str(item.get('uploadId') or ''))

        # Same per-file follow-up as single-file finalize above, just inline
        # in this loop instead of a separate request.
        app._invalidate_metadata_scan_cache(user_id)
        metadata = None
        try:
            if duplicates:
                metadata = timed_call('metadata_read', app.metadata_table_client.get_entity,
                                      partition_key=user_id, row_key=final_name)
            elif folded:
                # Already stored by the write that created the row; its copy, with that write's ETag,
                # starts the next update.
                metadata = written_row[0] if written_row else None
            else:
                metadata = timed_call('metadata_stamp', app._update_metadata_entity_fields, user_id, final_name, finalize_updates,
                                      **_from_row(written_row[0] if written_row else None))
        except Exception:
            app.app.logger.debug('Could not stamp finalize metadata for %s', final_name)

        hash_mismatch = False
        try:
            if metadata is None:
                metadata = timed_call('metadata_read', app.metadata_table_client.get_entity, partition_key=user_id, row_key=final_name)
            if metadata.get('upload_sha256_expected') and metadata.get('upload_sha256_match') is False:
                hash_mismatch = True
        except Exception:
            pass
        if hash_mismatch:
            results.append({
                'index': idx,
                'filename': final_name,
                'error': 'Upload hash mismatch',
                'uploadSha256Match': metadata.get('upload_sha256_match') if metadata else False,
            })
            continue

        processing_rejection = None
        if not duplicates and (item.get('clientProcessing') or item.get('clientProcessingReport')):
            try:
                metadata = timed_call('client_processing', app.apply_client_processing_results_for_file,
                    user_id,
                    final_name,
                    client_processing=item.get('clientProcessing'),
                    client_processing_report=item.get('clientProcessingReport'),
                    client_asset_id=str(item.get('clientAssetId') or item.get('uploadId') or ''),
                    **_from_row(metadata),
                )
            except Exception as exc:
                processing_rejection = rejection_reason(exc, domain='processing')
                app.app.logger.exception('Inline client processing update failed for %s', final_name)
        try:
            metadata = metadata or timed_call('metadata_read', app.metadata_table_client.get_entity, partition_key=user_id, row_key=final_name)
        except Exception:
            pass
        packet_accepted = False
        packet_rejection = 'backend_disabled' if not uploads_enabled(final_name) else 'processing_isolated' if isolated(metadata) else None
        # A photo's packet is stored together with its receipt: one update of the row instead of two. A
        # video's packet is read back from the row right away, so it is stored on its own.
        deferred_packet = None
        if not duplicates and not isolated(metadata) and item.get('clientMetadata'):
            try:
                if app.is_video_file(final_name):
                    timed_call('metadata_packet', stamp_candidate, app, user_id, final_name, item['clientMetadata'],
                               anonymous_blob_name, total_size, str(item.get('sha256') or ''), metadata)
                    from video_metadata import apply_browser_video_metadata
                    metadata = timed_call('metadata_packet', apply_browser_video_metadata, app, user_id, final_name,
                                          str(item.get('clientAssetId') or item.get('uploadId') or ''))
                else:
                    deferred_packet = timed_call('metadata_packet', stamp_candidate, app, user_id, final_name, item['clientMetadata'],
                                                 anonymous_blob_name, total_size, str(item.get('sha256') or ''), metadata, True)
                packet_accepted = uploads_enabled(final_name)
            except Exception as exc:
                packet_rejection = rejection_reason(exc)
                app.app.logger.info('Metadata sidecar rejected for %s; original fallback=%s', final_name, not app.is_video_file(final_name))
        receipt_stored = record_receipt(app, user_id, final_name, item, packet_accepted=packet_accepted,
                                        packet_rejection=packet_rejection, processing_rejection=processing_rejection,
                                        duplicate=bool(duplicates),
                                        **({'extra_updates': deferred_packet} if deferred_packet else {}), **_from_row(metadata))
        if deferred_packet and not receipt_stored:
            # No receipt to carry it (older client, or the receipt write failed): store the packet on its own.
            try:
                timed_call('metadata_packet', app._update_metadata_entity_fields, user_id, final_name, deferred_packet,
                           **_from_row(metadata))
            except Exception as exc:
                packet_rejection = rejection_reason(exc)
                packet_accepted = False
                app.app.logger.info('Metadata sidecar rejected for %s; original fallback=%s', final_name, not app.is_video_file(final_name))
        if not duplicates:
            attach_live_photo(user_id, final_name, metadata)
            try:
                timed_call('enqueues', processing_diagnostics.queued_call, app._queue_upload_processing, user_id, final_name, item)
            except Exception:
                app.app.logger.exception('Failed to queue post-finalize processing for %s', final_name)
            try:
                timed_call('enqueues', app._queue_people_clustering_after_face_processing, user_id, final_name, metadata)
            except Exception:
                app.app.logger.exception('Failed to auto-queue clustering for %s', final_name)

        results.append({
            'index': idx,
            'uploadId': item.get('uploadId') or '',
            'filename': final_name,
            'bytesReceived': total_size,
            'totalSize': total_size,
            'complete': True,
            'duplicates': duplicates,
            'clientProcessingLateResultWaitSeconds': 0,
            'processingIsolated': isolated(metadata),
        })
        upload_finalized(total_size)
        processing_diagnostics.upload_event(user_id, final_name, item, size=total_size,
                                           duplicate=bool(duplicates), video=app.is_video_file(final_name))

    if any(result.get('complete') for result in results):
        _queue_idle_hash_refresh(user_id)
    upload_results(results)
    # Evidence for whether finalize-batch's per-file queue sends/job-status
    # writes are worth batching across files: every finalize already runs
    # inside perf_instrumentation's per-request storage-call scope (see
    # install_storage_tracing), so the queue sends and jobs-table writes this
    # loop triggered are already counted there -- this just surfaces them as
    # an explicit per-file rate instead of requiring someone to read the raw
    # io_top breakdown and do the division by hand.
    try:
        sc = app.perf_instrumentation.current_scope()
        if sc is not None and results:
            queue_sends = sum(int(row[0]) for label, row in sc.ops.items() if label.startswith('queue:'))
            job_table_operations = sum(
                int(row[0]) for label, row in sc.ops.items()
                if label.startswith('table:') and label.split(':', 2)[-1].split('(')[0] == app.JOBS_TABLE
            )
            job_table_writes = sum(
                int(row[0]) for label, row in sc.ops.items()
                if label.startswith(('table:POST:', 'table:PUT:', 'table:PATCH:', 'table:DELETE:'))
                and label.split(':', 2)[-1].split('(')[0] == app.JOBS_TABLE
            )
            app.perf_instrumentation.log_event(
                'finalize_batch_fanout', files=len(results),
                queue_sends=queue_sends, job_table_operations=job_table_operations,
                job_table_writes=job_table_writes,
                queue_sends_per_file=round(queue_sends / len(results), 2),
                job_table_operations_per_file=round(job_table_operations / len(results), 2),
                job_table_writes_per_file=round(job_table_writes / len(results), 2),
            )
    except Exception:
        pass
    return app.jsonify({'results': results})

@upload_bp.route('/upload/client-processing', methods=['POST'])
@upload_bp.route('/upload/client-processing/', methods=['POST'])
@upload_bp.route('/api/upload/client-processing', methods=['POST'])
@upload_bp.route('/api/upload/client-processing/', methods=['POST'])
@instrument_upload('/upload/client-processing')
def upload_client_processing_results():
    user_id, error = timed_call('initialization', app._require_user_id)
    if error:
        return error
    blocked = timed_call('initialization', app._library_cleanup_block_reason, user_id)
    if blocked:
        return app.jsonify({'error': blocked, 'code': 'cleanup_in_progress'}), 409
    data = timed_call('initialization', app.request.get_json, silent=True) or {}
    upload_count('files', 1)
    filename = app._validate_media_filename(data.get('filename', ''))
    if not filename:
        return app.jsonify({'error': 'Invalid filename'}), 400
    claimed_steps_raw = data.get('claimedSteps')
    claimed_steps = (
        [str(s).strip() for s in claimed_steps_raw if str(s).strip()]
        if isinstance(claimed_steps_raw, list) else None
    )
    upload_count('steps', len(claimed_steps) if claimed_steps is not None else 0)
    try:
        metadata = timed_call('client_processing', app.apply_client_processing_results_for_file,
            user_id,
            filename,
            client_processing=data.get('clientProcessing'),
            client_processing_report=data.get('clientProcessingReport'),
            client_asset_id=str(data.get('clientAssetId') or data.get('uploadId') or ''),
            thumbnail_already_uploaded=bool(data.get('thumbnailAlreadyUploaded')),
            claimed_steps=claimed_steps,
            lease_owner=data.get('leaseId'),
            expected_processing_revision=data.get('processingRevision'),
            expected_processing_fence=data.get('processingFence'),
        )
    except Exception as exc:
        from processing_completion import StaleProcessingResult
        if isinstance(exc, StaleProcessingResult):
            return app.jsonify({'error': str(exc), 'code': 'stale_processing_result'}), 409
        app.app.logger.exception('Late browser processing update failed for %s', filename)
        message = str(exc)
        if 'deleted' in message.lower():
            return app.jsonify({'error': 'Photo has been deleted'}), 410
        return app.jsonify({'error': 'Client processing update failed'}), 500

    # apply_client_processing_results_for_file writes via storage_utils,
    # bypassing _update_metadata_entity_fields.
    app._invalidate_metadata_scan_cache(user_id)

    try:
        timed_call('enqueues', app._queue_people_clustering_after_face_processing, user_id, filename, metadata)
    except Exception:
        app.app.logger.exception('Failed to auto-queue clustering after browser processing update for %s', filename)
    return app.jsonify({
        'uploadId': data.get('uploadId') or '',
        'filename': filename,
        'accepted': True,
        'statuses': {
            'preview': metadata.get('preview_status'),
            'thumbnail': metadata.get('thumbnail_status'),
            'face': metadata.get('face_status'),
            'aiVision': metadata.get('ai_vision_status'),
            'mapDetection': metadata.get('map_detection_status'),
            'exif': metadata.get('exif_status'),
            'ocr': metadata.get('ocr_status'),
        },
    })

@upload_bp.route('/upload/processing/pending', methods=['GET'])
@upload_bp.route('/upload/processing/pending/', methods=['GET'])
@upload_bp.route('/api/upload/processing/pending', methods=['GET'])
@upload_bp.route('/api/upload/processing/pending/', methods=['GET'])
def upload_processing_pending():
    user_id, error = app._require_user_id()
    if error:
        return error

    if app.metadata_table_client is None:
        app.app.logger.warning('Browser processing pending requested before metadata table was configured.')
        return app.jsonify({'pending': []})

    try:
        # Raised from 25: the frontend's pending-drain now fetches a real batch
        # (PENDING_PROCESSING_BATCH_SIZE=40, see AppServicesProvider.tsx) up
        # front for its lanes to work through, decoupled from lane count --
        # capping this below that silently truncated the batch every time.
        limit = max(1, min(int(app.request.args.get('limit', '1') or 1), 60))
    except ValueError:
        return app.jsonify({'error': 'Invalid limit'}), 400

    try:
        # Streamed: only the (few) pending items are ever retained.
        pending = []
        for entity in app._iter_metadata_rows_for_user(
            user_id,
            select=app.BROWSER_PROCESSING_PENDING_SELECT,
            purpose='browser_processing_pending',
        ):
            item = app._browser_processing_pending_item(entity)
            if item:
                pending.append(item)
    except Exception as exc:
        app.app.logger.warning('Browser processing pending scan failed for %s: %s', user_id, exc, exc_info=True)
        return app.jsonify({'pending': []})

    pending.sort(key=lambda item: str(item.get('lastProcessingUpdate') or ''))
    bounded = pending[:limit]
    for item in bounded:
        # Mint SAS against the physical blob (anonymous UUID for anonymized photos),
        # then drop the internal marker so it isn't exposed to the browser.
        physical_name = item.pop('_blobName', None) or item['filename']
        try:
            url, expires_at = app._create_scoped_blob_url(app.BLOB_IMAGE_CONTAINER, physical_name, minutes=10)
            item['sourceUrl'] = url
            item['sourceExpiresAt'] = expires_at
        except Exception:
            app.app.logger.warning('Failed to mint browser processing source URL for %s', item.get('filename'), exc_info=True)
        try:
            thumbnail_url, thumbnail_expires_at = app._create_direct_thumbnail_upload_blob_url(physical_name)
            item['thumbnailUploadUrl'] = thumbnail_url
            item['thumbnailUploadExpiresAt'] = thumbnail_expires_at
        except Exception:
            app.app.logger.warning('Failed to mint browser thumbnail upload URL for %s', item.get('filename'), exc_info=True)
    return app.jsonify({'pending': bounded, 'totalPending': len(pending)})

@upload_bp.route('/upload/processing/claim', methods=['POST'])
@upload_bp.route('/upload/processing/claim/', methods=['POST'])
@upload_bp.route('/api/upload/processing/claim', methods=['POST'])
@upload_bp.route('/api/upload/processing/claim/', methods=['POST'])
def upload_processing_claim():
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    filename = app._validate_media_filename(str(data.get('filename') or '')) or ''
    if not filename:
        return app.jsonify({'error': 'Missing filename'}), 400
    lease_owner = str(data.get('leaseId') or data.get('ownerId') or f'browser-{app.uuid.uuid4()}').strip()
    requested_steps = data.get('steps')
    steps = [str(step or '').strip() for step in requested_steps] if isinstance(requested_steps, list) else None
    response, status = app._claim_processing_lease_response(user_id, filename, lease_owner, steps, data.get('blobName'))
    return app.jsonify(response), status

@upload_bp.route('/upload/processing/claim-batch', methods=['POST'])
@upload_bp.route('/upload/processing/claim-batch/', methods=['POST'])
@upload_bp.route('/api/upload/processing/claim-batch', methods=['POST'])
@upload_bp.route('/api/upload/processing/claim-batch/', methods=['POST'])
def upload_processing_claim_batch():
    """Claim leases for several photos in one round trip.

    Scoped deliberately to "claim what you're about to start on right now"
    (the frontend only ever batches this to its current lane count, not its
    whole fetched pending batch) -- claiming far more than that upfront would
    hold leases on photos no lane has reached yet, and could let them expire
    before anyone actually processes them. Each item's claim is still fully
    independent (own read/write, own success/failure), same as calling
    /upload/processing/claim in a loop; this only collapses the HTTP round
    trips, not the lease semantics.
    """
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    items = data.get('items')
    if not isinstance(items, list) or not items:
        return app.jsonify({'error': 'items must be a non-empty list'}), 400
    if len(items) > app.MAX_CLAIM_BATCH_ITEMS:
        return app.jsonify({'error': f'Too many items (max {app.MAX_CLAIM_BATCH_ITEMS})'}), 400

    results = []
    for raw_item in items:
        if not isinstance(raw_item, dict):
            results.append({'claimed': False, 'reason': 'invalid_item'})
            continue
        filename = app._validate_media_filename(str(raw_item.get('filename') or '')) or ''
        if not filename:
            results.append({'claimed': False, 'reason': 'invalid_filename'})
            continue
        lease_owner = str(raw_item.get('leaseId') or raw_item.get('ownerId') or f'browser-{app.uuid.uuid4()}').strip()
        requested_steps = raw_item.get('steps')
        steps = [str(step or '').strip() for step in requested_steps] if isinstance(requested_steps, list) else None
        response, _status = app._claim_processing_lease_response(user_id, filename, lease_owner, steps, raw_item.get('blobName'))
        results.append({'filename': filename, **response})

    return app.jsonify({'results': results})

@upload_bp.route('/upload/processing/heartbeat', methods=['POST'])
@upload_bp.route('/upload/processing/heartbeat/', methods=['POST'])
@upload_bp.route('/api/upload/processing/heartbeat', methods=['POST'])
@upload_bp.route('/api/upload/processing/heartbeat/', methods=['POST'])
def upload_processing_heartbeat():
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    filename = app._validate_media_filename(str(data.get('filename') or '')) or ''
    lease_id = str(data.get('leaseId') or '')
    try:
        fence_options = {'expected_processing_fence': data['processingFence']} if 'processingFence' in data else {}
        lease = app.heartbeat_processing_lease(user_id, filename, lease_id, lease_seconds=120, **fence_options)
    except Exception as exc:
        app.app.logger.exception('Processing lease heartbeat failed')
        return app.jsonify({'ok': False, 'reason': 'lease_missing'}), 409
    return app.jsonify({'ok': True, 'expiresAt': lease.get('leaseExpiresAt') or ''})

@upload_bp.route('/upload/processing/release', methods=['POST'])
@upload_bp.route('/upload/processing/release/', methods=['POST'])
@upload_bp.route('/api/upload/processing/release', methods=['POST'])
@upload_bp.route('/api/upload/processing/release/', methods=['POST'])
def upload_processing_release():
    user_id, error = app._require_user_id()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    filename = app._validate_media_filename(str(data.get('filename') or '')) or ''
    lease_id = str(data.get('leaseId') or '')
    if not filename or not lease_id:
        return app.jsonify({'error': 'filename and leaseId are required'}), 400
    fence_options = {'expected_processing_fence': data['processingFence']} if 'processingFence' in data else {}
    app.release_processing_lease(user_id, filename, lease_id, **fence_options)
    return app.jsonify({'ok': True})

@upload_bp.route('/upload/cancel', methods=['POST'])
@upload_bp.route('/upload/cancel/', methods=['POST'])
@upload_bp.route('/api/upload/cancel', methods=['POST'])
@upload_bp.route('/api/upload/cancel/', methods=['POST'])
def cancel_uploads():
    user_id, error = app._require_user_id()
    if error:
        return error

    data = app.request.get_json(silent=True) or {}
    files = data.get('files', [])
    if not isinstance(files, list) or not files:
        return app.jsonify({'error': 'files must be a non-empty list'}), 400

    cleaned = []
    errors = []
    for item in files:
        if not isinstance(item, dict):
            errors.append({'filename': '<unknown>', 'error': 'Invalid file entry'})
            continue

        original_name = str(item.get('filename') or '')
        safe_name = app._validate_media_filename(original_name)
        if not safe_name:
            errors.append({'filename': original_name or '<unknown>', 'error': 'Invalid filename'})
            continue

        result = app._cleanup_failed_upload(user_id, safe_name, str(item.get('uploadId') or ''))
        cleaned.append(result)
        if result['errors']:
            errors.append({'filename': safe_name, 'error': '; '.join(result['errors'])})

    return app.jsonify({
        'success': len(errors) == 0,
        'cleaned': cleaned,
        'errors': errors,
    }), 200 if len(errors) == 0 else 207

# The shadow protocol is explicitly feature-gated and never alters legacy intake.
from routes.upload_wave_shadow import register_routes as _register_wave_shadow_routes
_register_wave_shadow_routes(upload_bp)

from routes.upload_wave_live import install as _install_live_wave_admission
_install_live_wave_admission(upload_bp)
