"""Blueprint: people routes, extracted from app.py.

Auto-extracted 2026-09-15 as part of the backend modularity pass -- shared
helpers/caches/table clients stay in app.py (imported as `app` and referenced
as app.<name> throughout, matching the exact late-binding lookup semantics
the code relied on when these functions lived in app.py directly, so
test-time monkeypatching of app.<name> globals still works unchanged).
"""
from concurrent.futures import ThreadPoolExecutor

from flask import Blueprint

import person_photos

import app

people_bp = Blueprint('people', __name__)

@people_bp.route('/api/persons/index', methods=['GET'])
def people_index():
    # Hands the browser a direct SAS URL to the per-user people-index blob
    # ({personId, name, isNamed, faceCount, coverFaceId, coverFilename,
    # coverBbox, updatedAt} for every person) -- see localPeopleIndex.ts on
    # the frontend, which downloads this once per session so the People grid
    # can render the whole list client-side instead of list_persons's
    # hardcoded single page (the live frontend calls listPersons(undefined,
    # 0, 200) -- anyone with 201+ clusters silently never sees the rest).
    # Own manifest/dirty-cycle -- see get_user_people_index's module comment
    # in storage_utils.py.
    #
    # allow_sync_build=False + 200 (not 503) on unavailable: same fix as
    # photos_sort_index/albums_index (see those routes' comments) -- this
    # gates the People list's initial load, so it must never block on a cold
    # full build, and a 503 would hit httpClient.ts's cold-start retry loop
    # before the frontend's fallback-to-listPersons path ever got a chance
    # to run.
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'available': False})
    try:
        people_index_data = app.get_user_people_index(user_id, allow_refresh=True, allow_sync_build=False)
    except Exception:
        people_index_data = None
    if people_index_data is None:
        return app.jsonify({'available': False})
    try:
        container_name, blob_name = app.get_people_index_blob_location(user_id)
        index_url, expires_at = app._create_stable_read_sas_url(container_name, blob_name)
    except Exception:
        app.app.logger.exception('Failed to mint people index SAS URL for %s', user_id)
        return app.jsonify({'available': False})
    return app.jsonify({
        'available': True,
        'indexUrl': index_url,
        'expiresAt': expires_at,
        'sourceVersion': people_index_data.get('source_version'),
        'updatedAt': people_index_data.get('updated_at'),
    })

PEOPLE_PAGE_MAX = 500


@people_bp.route('/api/persons/page', methods=['GET'])
def people_page():
    """One page of the people list (named clusters first), cut from the cached people index, so the
    People page loads a screenful and fetches more as the user scrolls instead of downloading every
    cluster. ``q`` filters by name (``unnamed`` matches unnamed clusters); ``ids`` returns exactly
    those clusters (deep links, merge pickers). ``available: false`` while the index is still building."""
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        app.app.logger.warning('people_page unavailable: people tables not configured on this role')
        return app.jsonify({'available': False, 'reason': 'features-unavailable'})
    try:
        offset = max(0, int(app.request.args.get('offset', 0)))
        limit = max(1, min(PEOPLE_PAGE_MAX, int(app.request.args.get('limit', 120))))
    except ValueError:
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400
    try:
        data = app.get_user_people_index(user_id, allow_refresh=True, allow_sync_build=False, copy_rows=False)
    except Exception:
        app.app.logger.warning('people_page index read failed for %s', user_id, exc_info=True)
        data = None
    if data is None:
        # No people index yet. A library with no people at all (new, or nothing processed yet) has
        # nothing to build: answer "empty" instead of "still preparing" forever. If people exist, ask
        # the worker for the missing index.
        try:
            first = next(iter(app.person_table_client.query_entities(
                f"PartitionKey eq '{app._escape_odata(user_id)}'", select=['RowKey'])), None)
        except Exception:
            first = 'unknown'
        if first is None:
            return app.jsonify({'available': True, 'rows': [], 'total': 0, 'offset': 0, 'hasMore': False,
                                'namedCount': 0, 'unnamedCount': 0, 'libraryTotal': 0})
        try:
            app._trigger_indexer_rebuild(user_id, reason='people-index-missing', scope='people')
        except Exception:
            app.app.logger.warning('Could not request a people index build for %s', user_id, exc_info=True)
        app.app.logger.warning('people_page index-missing for %s (build requested)', user_id)
        return app.jsonify({'available': False, 'reason': 'index-missing'})
    rows = data.get('rows') or []
    named = sum(1 for r in rows if r.get('isNamed'))
    ids = {i for i in (app.request.args.get('ids') or '').split(',') if i}
    needle = (app.request.args.get('q') or '').strip().lower()
    if ids:
        matches = [r for r in rows if str(r.get('personId')) in ids]
    elif needle:
        matches = [r for r in rows if needle in str(r.get('name') or '').lower()]
    else:
        matches = rows
    window = matches[offset:offset + limit]
    return app.jsonify({
        'available': True,
        'rows': [{k: r.get(k) for k in ('personId', 'name', 'isNamed', 'faceCount', 'coverFaceId', 'coverFilename')} for r in window],
        'total': len(matches),
        'sourceVersion': data.get('source_version'),
        'offset': offset,
        'hasMore': offset + len(window) < len(matches),
        'namedCount': named,
        'unnamedCount': len(rows) - named,
        'libraryTotal': len(rows),
    })

@people_bp.route('/api/persons/<person_id>', methods=['GET'])
def get_person(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    try:
        person = app.person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return app.jsonify({'error': 'Not found'}), 404

    # An unnamed cluster has a blank name on its row. It used to be given (and saved with) the next
    # "Unnamed N" here, via a helper that no longer exists -- every blank-named cluster 500'd. The
    # people list numbers unnamed clusters itself, so this just reports a neutral label and writes nothing.
    name = str(person.get('name', '') or '').strip() or 'Unnamed'

    # A person with overflow shards is one person: the shards' faces are listed with the first row's, and
    # each face is checked against the row that owns it.
    owner_by_face = {}
    for row_id in app._person_group_ids(user_id, person_id):
        try:
            row = person if row_id == person_id else app.person_table_client.get_entity(partition_key=user_id, row_key=row_id)
            for fid in app.json.loads(row.get('faceIds', '[]')):
                owner_by_face.setdefault(str(fid), row_id)
        except Exception:
            continue
    face_ids = list(owner_by_face)

    # Optional paging: ?offset=&limit= returns that window of the person's faces (best faces first),
    # so a person with tens of thousands of photos opens on its first screenful. Without ``limit``
    # every face is returned, as before.
    try:
        offset = max(0, int(app.request.args.get('offset', 0)))
        limit = int(app.request.args.get('limit', 0))
    except ValueError:
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400

    # Face rows come from a targeted multi-key fetch scoped to this person's own faceIds --
    # cost scales with this person's face count, not the account's (a 50,000-face person used
    # to be a full-account scan on every open; see _load_face_rows_by_ids). Any id a chunked
    # fetch still misses (row vanished mid-request) falls back to an individual point read.
    face_ids = [str(fid) for fid in face_ids]
    summary = app._load_face_rows_by_ids(user_id, face_ids)
    missing = [fid for fid in face_ids if fid not in summary]
    extra = {}
    if missing:
        def _fetch_face(fid):
            try:
                return fid, app.face_table_client.get_entity(partition_key=user_id, row_key=fid)
            except Exception:
                return fid, None
        extra = {fid: face for fid, face in app._io_pool_map(_fetch_face, missing) if face is not None}

    active = []
    for fid in face_ids:
        face = summary.get(fid) or extra.get(fid)
        if face is None:
            continue
        try:
            if app._face_is_rejected(face) or not app._face_is_owned_by_person(face, owner_by_face.get(fid, person_id)):
                continue
        except Exception:
            continue
        active.append((app._face_preview_priority(face), fid, face))
    active.sort(key=lambda item: item[0], reverse=True)

    window = active[offset:offset + limit] if limit > 0 else active
    faces = []
    for _priority, fid, face in window:
        try:
            bbox = face.get('bbox', '{}')
            faces.append({
                'faceId': fid,
                'filename': face.get('filename'),
                'thumbnailUrl': app._face_thumbnail_url(str(face.get('filename') or ''), user_id),
                'bbox': app.json.loads(bbox) if isinstance(bbox, str) else (bbox or {}),
                'imageWidth': int(face.get('imageWidth', 0) or 0),
                'imageHeight': int(face.get('imageHeight', 0) or 0),
                'confidence': float(face.get('confidence', 0.0) or 0.0),
                'reviewStatus': face.get('reviewStatus') or '',
                'suspiciousReason': face.get('suspiciousReason') or '',
            })
        except Exception:
            continue

    response = {'personId': person_id, 'name': name, 'faces': faces, 'total': len(active), 'offset': offset}
    if limit > 0:
        response['hasMore'] = offset + limit < len(active)
    return app.jsonify(response)

@people_bp.route('/api/persons/<person_id>/photos', methods=['GET'])
def get_person_photos(person_id: str):
    """A page of one person's photos (filenames, best face first) with the exact total, read from the
    person-membership table (see person_photos.py). The browser turns the filenames into photo records with
    one /api/photos/lookup-batch call, so no face-table scan and no per-face work happens here."""
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available() or app.person_members_table_client is None:
        return app.jsonify({'error': 'People features not configured'}), 503
    try:
        app.person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return app.jsonify({'error': 'Not found'}), 404
    try:
        offset = max(0, int(app.request.args.get('offset', 0)))
        limit = max(1, min(500, int(app.request.args.get('limit', 120))))
    except ValueError:
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400
    names = person_photos.ranked_filenames(user_id, person_id, app.person_members_table_client, app.face_table_client,
                                             group_ids=app._person_group_ids(user_id, person_id))
    window = names[offset:offset + limit]
    return app.jsonify({'filenames': window, 'total': len(names), 'offset': offset, 'hasMore': offset + len(window) < len(names)})

def _confirm_faces_for_person(user_id: str, face_ids) -> set:
    """Mark every face of a just-named person as user-confirmed.

    A named cluster can hold thousands of faces. This used to read and upsert
    them one at a time (2 sequential storage round trips each, ~125 s p95 for
    big clusters, holding a web thread the whole time). Now the point reads
    fan out over a small pool and the writes go out as 100-row transactions
    (the Table Storage cap), falling back to single upserts if a transaction
    is rejected."""
    affected_files = set()
    ids = [str(f) for f in face_ids if f]
    if not ids:
        return affected_files

    def _read_and_confirm(face_id):
        try:
            face = app.face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except Exception:
            return None
        face['confirmedByUser'] = True
        face['reviewStatus'] = 'confirmed'
        face['rejected'] = False
        face.pop('suspiciousReason', None)
        face.pop('rejectedReason', None)
        face.pop('rejectedAt', None)
        face['confidence'] = max(float(face.get('confidence', 0.0) or 0.0), 1.0)
        return face

    with ThreadPoolExecutor(max_workers=min(16, len(ids))) as executor:
        faces = [f for f in executor.map(_read_and_confirm, ids) if f is not None]
    for face in faces:
        filename = str(face.get('filename') or '')
        if filename:
            affected_files.add(filename)

    def _write_chunk(chunk):
        submit = getattr(app.face_table_client, 'submit_transaction', None)
        if submit is not None:
            try:
                submit([('upsert', face) for face in chunk])
                return
            except Exception:
                app.app.logger.warning('Face confirm transaction failed; falling back to single upserts', exc_info=True)
        for face in chunk:
            try:
                app.face_table_client.upsert_entity(face)
            except Exception:
                continue

    chunks = [faces[i:i + 100] for i in range(0, len(faces), 100)]
    if chunks:
        with ThreadPoolExecutor(max_workers=min(8, len(chunks))) as executor:
            list(executor.map(_write_chunk, chunks))
    return affected_files


def _save_person_label(user_id, person_id, name):
    """Save the label and its recoverable publication intent in one source write."""
    table = getattr(app.person_table_client, '_table_client', app.person_table_client)
    for _ in range(5):
        try:
            person = table.get_entity(partition_key=user_id, row_key=person_id)
        except app.ResourceNotFoundError:
            return None
        if str(person.get('name') or '') == name and not person.get('labelPending'):
            return dict(person)
        old_named = app._person_entity_is_named(person)
        new_named = bool(name.strip()) and not app._is_unnamed_name(name)
        pending = str(app.uuid.uuid4())
        changed = dict(person, name=name, labelPending=pending,
                       labelMembershipPending=bool(person.get('labelMembershipPending') or old_named != new_named))
        if old_named != new_named:
            changed['labelRewriteFaceIds'] = ''      # the whole person's photos change, not just a merge's moved ones
        revision_required = (old_named != new_named and app.PEOPLE_ASSIGNMENT_ENGINE == 'faiss'
                             and app.blob_service_client is not None)
        if revision_required:
            from clustering_lease import mark_library_changed
            mark_library_changed(app.blob_service_client, app.BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, user_id)
        try:
            table.update_entity(changed, etag=person.metadata['etag'],
                                match_condition=app.MatchConditions.IfNotModified)
        except app.ResourceModifiedError:
            continue
        finally:
            if revision_required:
                mark_library_changed(app.blob_service_client, app.BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, user_id)
        app._invalidate_people_scan_cache(user_id)
        return changed
    raise RuntimeError('Concurrent person label update')


def _save_person_labels(user_id, person_ids, name):
    """_save_person_label for many rows: person_id -> saved row (None when missing).

    A group of up to SOFT_DELETE_TRANSACTION_SIZE rows commits in one ETag-guarded transaction, and the
    rows are read in parallel. A person with hundreds of overflow shards took a minute when each was
    saved in turn. A group that loses a race falls back to the single-row path for its rows."""
    ids = list(dict.fromkeys(str(pid) for pid in person_ids if pid))
    if len(ids) <= 1:
        return {pid: _save_person_label(user_id, pid, name) for pid in ids}
    table = getattr(app.person_table_client, '_table_client', app.person_table_client)
    new_named = bool(name.strip()) and not app._is_unnamed_name(name)
    results = {}

    columns = ['name', 'labelPending', 'labelMembershipPending']

    def _load(pid):
        try:
            return table.get_entity(partition_key=user_id, row_key=pid)
        except app.ResourceNotFoundError:
            return None

    def _single(pid):
        return _save_person_label(user_id, pid, name)

    _clock = app.time.perf_counter
    _stats = {'read': 0.0, 'mark': 0.0, 'tx': 0.0, 'fallback': 0.0}
    _t = _clock()
    if len(ids) >= 20:
        # One light partition read instead of a point read per row; the ETags come with it.
        wanted = set(ids)
        rows = {str(r['RowKey']): r for r in table.query_entities(
            f"PartitionKey eq '{app._escape_odata(user_id)}'", select=['RowKey', *columns]) if str(r['RowKey']) in wanted}
        loaded = lambda group: [rows.get(pid) for pid in group]
    else:
        loaded = lambda group: app._io_pool_map(_load, group, workers=app.DELETE_IO_CONCURRENCY)
    _stats['read'] += _clock() - _t

    for start in range(0, len(ids), app.SOFT_DELETE_TRANSACTION_SIZE):
        group = ids[start:start + app.SOFT_DELETE_TRANSACTION_SIZE]
        operations, written, fallback, named_state_changes = [], {}, [], False
        for pid, person in zip(group, loaded(group)):
            if person is None:
                results[pid] = None
                continue
            if str(person.get('name') or '') == name and not person.get('labelPending'):
                results[pid] = dict(person)
                continue
            old_named = app._person_entity_is_named(person)
            named_state_changes = named_state_changes or old_named != new_named
            # Only the label columns are sent: the row's embedding and membership stay as they are, and the
            # ETag guards the rest.
            changed = {'PartitionKey': user_id, 'RowKey': pid, 'name': name, 'labelPending': str(app.uuid.uuid4()),
                       'labelMembershipPending': bool(person.get('labelMembershipPending') or old_named != new_named)}
            if old_named != new_named:
                changed['labelRewriteFaceIds'] = ''
            operations.append(('update', changed, {
                'mode': app.UpdateMode.MERGE, 'etag': person.metadata['etag'],
                'match_condition': app.MatchConditions.IfNotModified}))
            written[pid] = changed
        if operations:
            revision_required = (named_state_changes and app.PEOPLE_ASSIGNMENT_ENGINE == 'faiss'
                                 and app.blob_service_client is not None)
            if revision_required:
                from clustering_lease import mark_library_changed
                mark_library_changed(app.blob_service_client, app.BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, user_id)
            _t = _clock()
            try:
                table.submit_transaction(operations)
                _stats['tx'] += _clock() - _t
                results.update(written)
            except Exception:
                app.app.logger.info('Label transaction for %s lost a race; %d rows one by one', user_id, len(written),
                                    exc_info=True)
                fallback = list(written)
            finally:
                if revision_required:
                    mark_library_changed(app.blob_service_client, app.BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, user_id)
        if fallback:
            _t = _clock()
            results.update(zip(fallback, app._io_pool_map(_single, fallback, workers=app.DELETE_IO_CONCURRENCY)))
            _stats['fallback'] += _clock() - _t
    _t = _clock()
    app._invalidate_people_scan_cache(user_id)
    app.app.logger.info('label batch timing rows=%d read=%.3fs tx=%.3fs fallback=%.3fs invalidate=%.3fs', len(ids),
                        _stats['read'], _stats['tx'], _stats['fallback'], _clock() - _t)
    return results


@people_bp.route('/api/persons/<person_id>/label', methods=['POST'])
def label_person(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    name = data.get('name', '')
    if not isinstance(name, str):
        return app.jsonify({'error': 'Invalid name'}), 400
    _t0 = app.time.perf_counter()
    person = _save_person_label(user_id, person_id, name)
    if person is None:
        return app.jsonify({'error': 'Not found'}), 404
    _t1 = app.time.perf_counter()
    shard_ids = app._person_shard_ids(user_id, person_id)
    try:
        _save_person_labels(user_id, shard_ids, name)         # the group shares one name (also for name search)
    except Exception:
        app.app.logger.warning('Could not label overflow persons of %s', person_id, exc_info=True)
    _t2 = app.time.perf_counter()
    app._apply_live_album_rename(user_id, person_id, name)
    _t3 = app.time.perf_counter()
    queued = app.publish_person_label_intent(user_id, person_id, person)
    app.app.logger.info('label timing save=%.3fs shards=%d shard_save=%.3fs album_rename=%.3fs publish=%.3fs',
                        _t1 - _t0, len(shard_ids), _t2 - _t1, _t3 - _t2, app.time.perf_counter() - _t3)
    return app.jsonify({'success': True, 'personId': person_id, 'name': name, 'autoAssignedFaces': 0,
                        'propagateJobId': None, 'indexRefreshPending': not queued})

@people_bp.route('/api/faces/crop/<face_id>', methods=['GET'])
def face_crop(face_id: str):
    """Return a cached cover crop generated from the original image when possible."""
    user_id, error = app._require_user_id()
    if error:
        return error
    if app.face_table_client is None:
        return app.jsonify({'error': 'Face data not available'}), 503
    try:
        entity = app.face_table_client.get_entity(partition_key=user_id, row_key=face_id)
    except Exception:
        return app.jsonify({'error': 'Not found'}), 404

    filename = entity.get('filename', '')
    bbox_raw = entity.get('bbox', '{}')
    img_w = int(entity.get('imageWidth', 0) or 0)
    img_h = int(entity.get('imageHeight', 0) or 0)

    if not filename or img_w <= 0 or img_h <= 0:
        return app.jsonify({'error': 'Incomplete face data'}), 422

    try:
        bbox = app.json.loads(bbox_raw) if isinstance(bbox_raw, str) else bbox_raw
    except Exception:
        return app.jsonify({'error': 'Invalid face bbox'}), 422

    x = int(bbox.get('left', bbox.get('x', 0)) or 0)
    y = int(bbox.get('top', bbox.get('y', 0)) or 0)
    w = int(bbox.get('width', 0))
    h = int(bbox.get('height', 0))
    if w <= 0 or h <= 0:
        return app.jsonify({'error': 'Invalid bbox dimensions'}), 422

    cover_blob = f"{app.hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}/{app.secure_filename(face_id)}.jpg"
    try:
        props = app.get_media_properties('cover', cover_blob)
        if props:
            # face_id is content-addressed (hash of filename+bbox, see
            # _deterministic_face_id) so a persisted cover is immutable for
            # its lifetime — safe to cache long. SAS URLs are day-aligned and
            # valid up to 48h (see _create_stable_read_sas_url), so 1h keeps
            # this well inside that window.
            resp = app.jsonify({'url': app.make_media_url(cover_blob, 'cover')})
            resp.headers['Cache-Control'] = 'public, max-age=3600, immutable'
            return resp
    except Exception:
        pass

    # The face's source photo may be stored under an anonymous UUID; resolve the
    # physical blob for both the image read and the thumbnail fallback below.
    source_blob = app._resolve_media_blob_name(user_id, filename)

    # Shared fallback: crop from the pre-generated thumbnail instead of the
    # original. Used both when the original can't be downloaded and when it
    # downloads fine but can't be decoded (e.g. a RAW/HEIC file where
    # conversion below also fails) -- either way we still have a usable image.
    def _crop_from_thumbnail():
        thumb_bytes = app.download_media_bytes('thumbnail', source_blob)
        with app.Image.open(app.io.BytesIO(thumb_bytes)) as img:
            tw, th = img.size
            sx = tw / img_w
            sy = th / img_h
            pad = max(1, int(min(w, h) * 0.15))
            left = max(0, int(x * sx) - pad)
            top = max(0, int(y * sy) - pad)
            right = min(tw, int((x + w) * sx) + pad)
            bottom = min(th, int((y + h) * sy) + pad)
            cropped = img.crop((left, top, right, bottom))
            buf = app.io.BytesIO()
            cropped.convert('RGB').save(buf, format='JPEG', quality=85)
            buf.seek(0)
            return 'data:image/jpeg;base64,' + app.base64.b64encode(buf.read()).decode('ascii')

    try:
        image_bytes = app.download_media_bytes('image', source_blob)
    except Exception:
        try:
            return app.jsonify({'url': _crop_from_thumbnail()})
        except Exception:
            return app.jsonify({'error': 'Image not available'}), 404

    try:
        metadata = app._get_metadata_entity(user_id, filename) or {}
        rotation = app._normalize_rotation(metadata.get('rotation', 0))
    except Exception:
        rotation = 0

    # Shared with storage_utils.py's background pre-generation (kicked right
    # after face detection -- see _warm_face_crops_for_photo) so both paths
    # crop pixels identically; this on-demand path only still runs for faces
    # the background warm-up hasn't gotten to yet (still queued, or predates
    # this fix).
    cover_bytes = app.crop_face_thumbnail(image_bytes, filename, bbox, img_w, img_h, rotation)
    if cover_bytes is None:
        try:
            return app.jsonify({'url': _crop_from_thumbnail()})
        except Exception:
            return app.jsonify({'error': 'Image not available'}), 404

    try:
        app.upload_media_file('cover', cover_blob, cover_bytes, 'image/jpeg')
        resp = app.jsonify({'url': app.make_media_url(cover_blob, 'cover')})
        resp.headers['Cache-Control'] = 'public, max-age=3600, immutable'
        return resp
    except Exception:
        data_url = 'data:image/jpeg;base64,' + app.base64.b64encode(cover_bytes).decode('ascii')
        return app.jsonify({'url': data_url})

@people_bp.route('/api/persons/<person_id>/confirm-face', methods=['POST'])
def confirm_face(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    face_id = data.get('faceId')
    if not face_id:
        return app.jsonify({'error': 'faceId required'}), 400

    try:
        app.person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return app.jsonify({'error': 'person not found'}), 404
    try:
        face = app.face_table_client.get_entity(partition_key=user_id, row_key=face_id)
    except Exception:
        return app.jsonify({'error': 'face not found'}), 404

    owner_id = app._owner_row_for_new_face(user_id, person_id, face_id)   # an overflow row when the person is full
    old_person_id = face.get('personId')
    if old_person_id and old_person_id != owner_id:
        app._remove_face_from_person(user_id, str(old_person_id), face_id)
    app._remove_face_from_other_people(user_id, face_id, owner_id)
    app._add_face_to_person(user_id, owner_id, face_id)
    face['personId'] = owner_id
    face['confirmedByUser'] = True
    face['reviewStatus'] = 'confirmed'
    face['rejected'] = False
    face.pop('suspiciousReason', None)
    face.pop('rejectedReason', None)
    face.pop('rejectedAt', None)
    face['confidence'] = max(float(face.get('confidence', 0.0) or 0.0), 1.0)
    app.face_table_client.upsert_entity(face)
    filename = face.get('filename')
    if filename:
        app._rebuild_metadata_faces_for_filename(user_id, filename)
    app._update_person_rep_embedding(user_id, person_id)
    return app.jsonify({'success': True, 'personId': person_id, 'faceId': face_id})

@people_bp.route('/api/persons/<person_id>/find-faces', methods=['POST'])
def find_person_faces(person_id: str):
    """Start (or run) identity propagation for this named person.

    Queue-first: long-running full-table scans run on the background worker when
    available. If the queue is unavailable (local/dev/no worker), fall back to
    inline execution so the feature still functions. If the queue exists but the
    send failed, answer with an error instead: an inline pass leaves no job record,
    so the per-person de-dupe can't see it, and the request can be cut off
    part-way through moving faces (2026-11-13).
    """
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    try:
        app.person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return app.jsonify({'error': 'person not found'}), 404

    queued = app._enqueue_propagate_job(user_id, person_id)
    if queued.get('status') == 'queued':
        return app.jsonify({
            'success': True,
            'queued': True,
            'status': 'queued',
            'personId': person_id,
            'propagateJobId': queued.get('jobId'),
            'autoAssignedFaces': 0,
            'autoAssigned': [],
            'suggestions': [],
            'candidateFaces': 0,
        })
    if queued.get('status') != 'unavailable':
        return app.jsonify({'error': 'Could not start Find more faces. Try again.'}), 503

    try:
        result = app._propagate_person_identity(user_id, person_id, apply=True, collect_suggestions=True)
    except Exception as exc:
        app.app.logger.exception('find_person_faces failed for %s', person_id)
        return app.jsonify({'error': 'Find faces failed'}), 500
    return app.jsonify({
        'success': True,
        'queued': False,
        'status': 'done',
        'personId': person_id,
        'propagateJobId': None,
        'autoAssignedFaces': int(result.get('autoAssignedCount') or 0),
        'autoAssigned': result.get('autoAssigned') or [],
        'suggestions': result.get('suggestions') or [],
        'candidateFaces': int(result.get('candidateFaces') or 0),
        'skipped': result.get('skipped'),
    })

@people_bp.route('/api/persons/<person_id>/suggested-faces/accept', methods=['POST'])
def accept_suggested_faces(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    face_ids = data.get('faceIds', [])
    if not isinstance(face_ids, list):
        return app.jsonify({'error': 'faceIds must be a list'}), 400
    try:
        app.person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return app.jsonify({'error': 'person not found'}), 404

    cleaned_ids = [str(raw_face_id or '').strip() for raw_face_id in face_ids]
    cleaned_ids = [fid for fid in cleaned_ids if fid]

    def _fetch_face(fid):
        try:
            return fid, app.face_table_client.get_entity(partition_key=user_id, row_key=fid)
        except Exception:
            return fid, None

    # Prefetch the reads concurrently (independent point-reads, I/O-bound); the
    # mutations below stay sequential since they touch shared per-person state
    # (_remove_face_from_person/_add_face_to_person) and must not race.
    with ThreadPoolExecutor(max_workers=app.DELETE_IO_CONCURRENCY) as executor:
        fetched_faces = dict(executor.map(_fetch_face, cleaned_ids))

    accepted = []
    affected_files = set()
    for face_id in cleaned_ids:
        face = fetched_faces.get(face_id)
        if face is None:
            continue
        owner_id = app._owner_row_for_new_face(user_id, person_id, face_id)   # an overflow row when the person is full
        old_person_id = str(face.get('personId') or '')
        if old_person_id and old_person_id != owner_id:
            app._remove_face_from_person(user_id, old_person_id, face_id)
        app._remove_face_from_other_people(user_id, face_id, owner_id)
        app._add_face_to_person(user_id, owner_id, face_id)
        face['personId'] = owner_id
        face['confirmedByUser'] = True
        face['reviewStatus'] = 'confirmed'
        face['rejected'] = False
        face.pop('assignedByPropagation', None)
        face.pop('suspiciousReason', None)
        face.pop('rejectedReason', None)
        face.pop('rejectedAt', None)
        face['confidence'] = max(float(face.get('confidence', 0.0) or 0.0), 1.0)
        try:
            app.face_table_client.upsert_entity(face)
        except Exception:
            continue
        filename = str(face.get('filename') or '')
        if filename:
            affected_files.add(filename)
        accepted.append(face_id)

    if accepted:
        app._update_person_rep_embedding(user_id, person_id)
        app._rebuild_metadata_faces_for_filenames(user_id, affected_files)
    return app.jsonify({'success': True, 'personId': person_id, 'acceptedFaces': len(accepted), 'accepted': accepted})

@people_bp.route('/api/persons/<person_id>/suggested-faces/decline', methods=['POST'])
def decline_suggested_faces(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    face_ids = data.get('faceIds', [])
    if not isinstance(face_ids, list):
        return app.jsonify({'error': 'faceIds must be a list'}), 400
    declined = app._add_declined_face_suggestions(user_id, person_id, [str(fid) for fid in face_ids])
    return app.jsonify({'success': True, 'personId': person_id, 'declinedFaces': declined})

@people_bp.route('/api/persons/<person_id>/delete', methods=['POST', 'DELETE'])
def delete_person_cluster(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    result = app._delete_person_cluster(user_id, person_id)
    if not result.get('deleted'):
        return app.jsonify({'error': 'person not found'}), 404
    app.mark_people_dirty(user_id, [person_id])
    # The table-client wrapper marks the People manifest dirty, but serving
    # roles cannot rebuild it themselves. Queue the narrow people/albums job
    # now instead of waiting for a later page read to request a full rebuild.
    try:
        app._trigger_indexer_rebuild(user_id, reason='person-delete', scope='people')
    except Exception:
        app.app.logger.warning('Could not queue People index rebuild after deleting %s', person_id, exc_info=True)
    return app.jsonify({'success': True, 'personId': person_id, **result})

@people_bp.route('/api/persons/delete', methods=['POST'])
def delete_person_clusters():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    person_ids = data.get('personIds', [])
    if not isinstance(person_ids, list):
        return app.jsonify({'error': 'personIds must be a list'}), 400

    deleted_person_ids = []
    errors = []
    affected_filenames = set()
    faces_updated = 0
    wanted = [str(raw or '').strip() for raw in person_ids]
    wanted = [pid for pid in dict.fromkeys(wanted) if pid]
    # Clusters are independent, so several are removed at once (tens of thousands can be selected).
    results = app._io_pool_map(
        lambda pid: app._delete_person_cluster(user_id, pid, rebuild_metadata=False), wanted, workers=6)
    for person_id_value, result in zip(wanted, results):
        if result.get('deleted'):
            deleted_person_ids.append(person_id_value)
            faces_updated += int(result.get('facesUpdated') or 0)
            affected_filenames.update(result.get('filenames') or [])
        else:
            errors.append({'personId': person_id_value, 'error': 'person not found'})

    metadata_rebuild = app._rebuild_metadata_faces_for_filenames(user_id, affected_filenames)
    if deleted_person_ids:
        app.mark_people_dirty(user_id, deleted_person_ids)
        # One coalesced trigger for the whole request. Large batches must not
        # enqueue one index job per cluster.
        try:
            app._trigger_indexer_rebuild(user_id, reason='people-delete', scope='people')
        except Exception:
            app.app.logger.warning('Could not queue People index rebuild after batch delete', exc_info=True)
    return app.jsonify({
        'success': len(errors) == 0,
        'deletedPersonIds': deleted_person_ids,
        'errors': errors,
        'facesUpdated': faces_updated,
        'metadataRebuild': metadata_rebuild,
    })

@people_bp.route('/api/persons/<person_id>/merge', methods=['POST'])
def merge_persons(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    merge_ids = data.get('mergeIds', [])
    if not isinstance(merge_ids, list):
        return app.jsonify({'error': 'mergeIds must be a list'}), 400

    try:
        core = app._merge_persons_core(user_id, person_id, merge_ids)
    except app.PersonMergeUnsupported as error:
        return app.jsonify({'error': str(error)}), 409
    if core is None:
        return app.jsonify({'error': 'base person not found'}), 404
    merge_id = core['mergeId']
    app.mark_people_dirty(user_id, [person_id, *merge_ids])
    try:
        app.touch_user_people_index_state(user_id)
    except Exception:
        app.app.logger.warning('Could not dirty People index after merge %s', merge_id, exc_info=True)
    try:
        app._trigger_indexer_rebuild(user_id, reason='people-merge', scope='people')
    except Exception:
        app.app.logger.warning('Could not queue People index rebuild after merge %s', merge_id, exc_info=True)

    # If the merged-into person is named, reuse its strengthened rep to reclaim
    # matching faces still sitting in unnamed clusters. That scans the entire face
    # table (the slowest part of a merge, and a past OOM driver), so hand it to the
    # queue-scaled worker instead of blocking this request; the reclaimed faces
    # surface on the next refresh. If the queue is unavailable, fall back to running
    # it inline so behaviour is unchanged when there is no worker. A failed send
    # skips it (see find_person_faces): the merge itself is done, and Find more
    # faces picks the rest up later.
    auto_assigned = 0
    propagate_job_id = None
    if app._person_is_named(user_id, person_id):
        queued = app._enqueue_propagate_job(user_id, person_id)
        if queued.get('status') == 'queued':
            propagate_job_id = queued.get('jobId')
        elif queued.get('status') != 'unavailable':
            app.app.logger.warning('Skipped identity propagation after merge for %s: %s', person_id, queued.get('status'))
        else:
            try:
                propagation = app._propagate_person_identity(user_id, person_id, apply=True, collect_suggestions=False)
                auto_assigned = int(propagation.get('autoAssignedCount') or 0)
            except Exception:
                app.app.logger.exception('Identity propagation after merge failed for %s', person_id)

    return app.jsonify({
        'success': True,
        'personId': person_id,
        'mergeId': merge_id,
        'autoAssignedFaces': auto_assigned,
        'propagateJobId': propagate_job_id,
    })

@people_bp.route('/api/persons/merge/batch', methods=['POST'])
def merge_persons_batch():
    """Bulk-approve several merge-suggestion pairs in one request.

    Each pair's face reassignment still runs sequentially (they're independent
    person ids, so this is safe), but identity propagation — the expensive
    full face-table scan that reclaims a named person's faces from unnamed
    clusters — is coalesced into a single background job covering every named
    target in the batch, instead of one job per pair. Approving suggestions
    one request at a time previously queued one propagate job per approval;
    the worker drains the clustering queue one message at a time, so a big
    batch drained as a slow drip of individual completion toasts over several
    minutes. See [[job-completion-notifications]] / bombardment fix.
    """
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    pairs = data.get('merges', [])
    if not isinstance(pairs, list) or not pairs:
        return app.jsonify({'error': 'merges must be a non-empty list'}), 400
    if len(pairs) > app.PEOPLE_MERGE_BATCH_MAX:
        return app.jsonify({'error': f'too many merges in one batch (max {app.PEOPLE_MERGE_BATCH_MAX})'}), 400

    results = []
    named_target_ids: app.List[str] = []
    seen_targets = set()
    dirty_person_ids: set = set()
    # One face-ownership snapshot for the whole batch (every merge's own writes invalidate the
    # shared cache, which would otherwise force a full face-table rescan per pair).
    face_summary = app._load_user_face_summary_by_id(user_id)
    for pair in pairs:
        target_id = str((pair or {}).get('targetPersonId') or (pair or {}).get('personId') or '') if isinstance(pair, dict) else ''
        source_ids = pair.get('mergeIds') if isinstance(pair, dict) else None
        if not target_id or not isinstance(source_ids, list) or not source_ids:
            results.append({'targetPersonId': target_id, 'success': False, 'error': 'invalid pair'})
            continue
        try:
            core = app._merge_persons_core(user_id, target_id, source_ids, face_summary=face_summary)
        except app.PersonMergeUnsupported as error:
            results.append({'targetPersonId': target_id, 'success': False, 'error': str(error)})
            continue
        if core is None:
            results.append({'targetPersonId': target_id, 'success': False, 'error': 'base person not found'})
            continue
        results.append({'targetPersonId': target_id, 'success': True, 'mergeId': core['mergeId']})
        dirty_person_ids.add(target_id)
        dirty_person_ids.update(source_ids)
        if target_id not in seen_targets and app._person_is_named(user_id, target_id):
            seen_targets.add(target_id)
            named_target_ids.append(target_id)

    propagate_job_id = None
    auto_assigned_total = 0
    if named_target_ids:
        queued = app._enqueue_propagate_batch_job(user_id, named_target_ids)
        if queued.get('status') == 'queued':
            propagate_job_id = queued.get('jobId')
        elif queued.get('status') != 'unavailable':
            app.app.logger.warning('Skipped identity propagation after batch merge: %s', queued.get('status'))
        else:
            # No worker available (local/dev): fall back to running each pass
            # inline so behaviour is unchanged when there is no queue.
            for target_id in named_target_ids:
                try:
                    propagation = app._propagate_person_identity(user_id, target_id, apply=True, collect_suggestions=False)
                    auto_assigned_total += int(propagation.get('autoAssignedCount') or 0)
                except Exception:
                    app.app.logger.exception('Identity propagation after batch merge failed for %s', target_id)

    if any(result.get('success') for result in results):
        app.mark_people_dirty(user_id, list(dirty_person_ids))
        try:
            app.touch_user_people_index_state(user_id)
        except Exception:
            app.app.logger.warning('Could not dirty People index after batch merge', exc_info=True)
        try:
            app._trigger_indexer_rebuild(user_id, reason='people-merge-batch', scope='people')
        except Exception:
            app.app.logger.warning('Could not queue People index rebuild after batch merge', exc_info=True)

    return app.jsonify({
        'success': all(r.get('success') for r in results),
        'results': results,
        'propagateJobId': propagate_job_id,
        'autoAssignedFaces': auto_assigned_total,
        'targetPersonIds': named_target_ids,
    })

@people_bp.route('/api/persons/merge/<merge_id>/undo', methods=['POST'])
def undo_merge(merge_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    try:
        merge_entry = app.merge_table_client.get_entity(partition_key=user_id, row_key=merge_id)
    except Exception:
        return app.jsonify({'error': 'merge not found'}), 404

    blob_name = str(merge_entry.get('payloadBlobName') or '')
    try:
        if blob_name:
            payload_bytes = app.download_file_from_blob(app.BLOB_MERGE_PAYLOADS_CONTAINER, blob_name)
            payload = app.json.loads(payload_bytes)
        else:
            # Legacy rows written before payload moved to Blob Storage still
            # carry the full snapshot inline.
            payload = app.json.loads(merge_entry.get('payload', '{}'))
    except Exception:
        return app.jsonify({'error': 'invalid merge payload'}), 500

    base = payload.get('base') or {}
    merged = payload.get('merged') or []
    face_map = payload.get('faceMap') or {}
    if payload.get('mode') == 'group':
        # A group merge only re-tagged person rows (no face or membership moved): put the saved rows back.
        # Rows go back with the name they have now; the saved names are then applied through the label path, so
        # the photos' metadata follows in the index worker rather than inside this request.
        saved = ([base] if base.get('RowKey') else []) + [m for m in merged if m.get('RowKey')]
        renames = {}

        def _current_name(row):
            try:
                return str(app.person_table_client.get_entity(partition_key=user_id, row_key=row['RowKey']).get('name') or '')
            except app.ResourceNotFoundError:
                return str(row.get('name') or '')

        restored_rows = []
        for row, current in zip(saved, app._io_pool_map(_current_name, saved, workers=16)):
            if current != str(row.get('name') or ''):
                renames[str(row['RowKey'])] = str(row.get('name') or '')
            restored_rows.append({**row, 'name': current})
        # A big group is hundreds of rows: write them in transactions, not one tracked write each.
        if app._write_entities_in_transactions(app.person_table_client, restored_rows) != len(restored_rows):
            return app.jsonify({'error': 'Could not restore every person row'}), 500
        restored_ids = [str(row['RowKey']) for row in saved]
        app._apply_person_names(user_id, renames)
        app._resync_person_rule_albums_for_many(user_id, restored_ids)
        app.mark_people_dirty(user_id, restored_ids)
        try:
            app.touch_user_people_index_state(user_id)
        except Exception:
            app.app.logger.warning('Could not dirty People index after undo %s', merge_id, exc_info=True)
        try:
            app.merge_table_client.delete_entity(partition_key=user_id, row_key=merge_id)
        except Exception:
            pass
        if blob_name:
            app._delete_blob_if_present(app.BLOB_MERGE_PAYLOADS_CONTAINER, blob_name)
        return app.jsonify({'success': True, 'mergeId': merge_id})

    _u0 = _um = app.time.perf_counter()
    _ustages = {}

    def _ustage(label):
        nonlocal _um
        now = app.time.perf_counter()
        _ustages[label] = round(now - _um, 3)
        _um = now

    affected_face_ids = set(str(fid) for fid in face_map.keys())
    try:
        affected_face_ids.update(str(fid) for fid in app.json.loads(base.get('faceIds', '[]') or '[]'))
    except Exception:
        pass
    for item in merged:
        try:
            affected_face_ids.update(str(fid) for fid in app.json.loads(item.get('faceIds', '[]') or '[]'))
        except Exception:
            pass

    app._write_entities_in_transactions(app.person_table_client, [
        row for row in [base, *merged] if row and 'PartitionKey' in row and 'RowKey' in row])
    _ustage('person_rows')

    # Repopulate photopersonmembers to match the just-restored faceIds arrays
    # -- _merge_persons_core's own dual-write moved these rows onto the merge
    # target; undo must move them back, or a future paginated membership
    # reader would disagree with the faceIds just restored above.
    # Member-row and face writes fan out: each used to be one sequential round trip per face
    # (thousands of faces for a big merged cluster).
    member_adds = []
    for entity in ([base] if base.get('RowKey') else []) + [m for m in merged if m.get('RowKey')]:
        restored_person_id = str(entity['RowKey'])
        try:
            restored_face_ids = app.json.loads(entity.get('faceIds', '[]') or '[]')
        except Exception:
            restored_face_ids = []
        member_adds.extend((restored_person_id, str(fid)) for fid in restored_face_ids)
    if app.person_members_table_client is not None:
        added_at = app.datetime.now(app.timezone.utc).isoformat()
        app._write_entities_in_transactions(app.person_members_table_client, [
            {'PartitionKey': pid, 'RowKey': fid, 'userId': user_id, 'addedAt': added_at}
            for pid, fid in member_adds if pid and fid])
        base_person_id = str(base.get('RowKey') or '')
        if base_person_id:
            app._write_entities_in_transactions(app.person_members_table_client, [
                {'PartitionKey': base_person_id, 'RowKey': str(fid)}
                for fid, original_pid in face_map.items() if str(original_pid or '') != base_person_id and fid
            ], operation='delete')

    _ustage('members')

    def _restored_face(item):
        fid, original_pid = item
        try:
            face_ent = app.face_table_client.get_entity(partition_key=user_id, row_key=fid)
            if original_pid:
                face_ent['personId'] = original_pid
            else:
                face_ent.pop('personId', None)
            face_ent.pop('confirmedByUser', None)
            try:
                current_confidence = float(face_ent.get('confidence', 0.0) or 0.0)
            except Exception:
                current_confidence = 0.0
            face_ent['confidence'] = min(current_confidence if current_confidence > 0 else 0.8, 0.95)
            return dict(face_ent)
        except Exception:
            return None

    restored_faces = [row for row in app._io_pool_map(_restored_face, list(face_map.items()), workers=16) if row]
    _ustage('read_faces')
    app._write_entities_in_transactions(app.face_table_client, restored_faces)
    _ustage('write_faces')

    affected_person_ids = set()
    if base.get('RowKey'):
        affected_person_ids.add(str(base['RowKey']))
    for m in merged:
        if m.get('RowKey'):
            affected_person_ids.add(str(m['RowKey']))
    # The embeddings and every restored person's photo metadata are left to the index worker (the durable
    # label intent a rename uses). A restored name can change every one of a person's photos, so each gets a
    # full rewrite rather than a narrow hint.
    deferred = bool(affected_person_ids) and all(
        app._defer_person_rewrite(user_id, person_id) for person_id in sorted(affected_person_ids))
    _ustage('defer_rewrite')
    if affected_person_ids and not deferred:
        restored_summary = app._load_user_face_summary_by_id(user_id)
        _ustage('scan')
        app._io_pool_map(lambda person_id: app._update_person_rep_embedding(user_id, person_id, face_summary=restored_summary),
                         sorted(affected_person_ids), workers=4)
        _ustage('rep_embeddings')
        app._rebuild_metadata_faces_for_filenames(
            user_id, app._filenames_for_face_ids(user_id, list(affected_face_ids), summary=restored_summary),
            face_summary=restored_summary)
        _ustage('metadata_rewrite')

    # The merge drained (rather than redirected) any live album that was
    # following a merged-away person, so each restored person -- base and
    # merged alike -- needs its own resync here to pick its album back up
    # with the just-restored faceIds, instead of leaving it empty until some
    # unrelated later event touches that person again.
    restored_person_ids = [str(entity['RowKey']) for entity in
                            ([base] if base.get('RowKey') else []) + [m for m in merged if m.get('RowKey')]]
    app._resync_person_rule_albums_for_many(user_id, restored_person_ids)

    try:
        app.merge_table_client.delete_entity(partition_key=user_id, row_key=merge_id)
    except Exception:
        pass
    if blob_name:
        app._delete_blob_if_present(app.BLOB_MERGE_PAYLOADS_CONTAINER, blob_name)
    _ustage('resync_and_cleanup')
    app.app.logger.info('undo timing faces=%d people=%d elapsed=%.3fs stages=%s', len(face_map), len(affected_person_ids),
                        app.time.perf_counter() - _u0, app.json.dumps(_ustages))

    return app.jsonify({'success': True, 'mergeId': merge_id})

@people_bp.route('/api/persons/merges', methods=['GET'])
def list_merges():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    # This partition also holds the people-repair snapshots (recluster / dedupe /
    # suspicious / membership), which serialize the entire people+faces+metadata
    # tables into multi-KB `payload` chunk rows (see _create_people_repair_snapshot).
    # Pulling full entities here materialised every one of those payloads into
    # memory just to skip them by `kind` on the next line — enough to OOM-kill the
    # replica on a large library. Project only the small columns the undo list
    # needs (never `payload`) and stream the rows instead of list()-ing them, so
    # the snapshot backups are never transferred or held in memory.
    select_cols = ['RowKey', 'kind', 'targetPersonId', 'mergedIds', 'targetName', 'mergedNames', 'createdAt']
    try:
        rows_iter = app.merge_table_client.query_entities(
            f"PartitionKey eq '{app._escape_odata(user_id)}'",
            select=select_cols,
        )
    except Exception:
        return app.jsonify({'merges': []})

    merges = []
    try:
        for row in rows_iter:
            try:
                if str(row.get('kind') or '').startswith(('recluster_snapshot', 'face_dedupe_snapshot', 'suspicious_face_snapshot', 'unblock_faces_snapshot', 'face_membership_snapshot')):
                    continue
                try:
                    merged_names = app.json.loads(row.get('mergedNames', '[]') or '[]')
                except Exception:
                    merged_names = []
                try:
                    merged_ids = app.json.loads(row.get('mergedIds', '[]') or '[]')
                except Exception:
                    merged_ids = []
                merges.append({
                    'mergeId': row['RowKey'],
                    'targetPersonId': row.get('targetPersonId'),
                    'mergedIds': merged_ids,
                    'targetName': row.get('targetName'),
                    'mergedNames': merged_names,
                    'createdAt': row.get('createdAt'),
                })
            except Exception:
                continue
    except Exception:
        # A mid-stream paging error still returns whatever was collected.
        pass
    return app.jsonify({'merges': merges})

@people_bp.route('/api/persons/<person_id>/not-face', methods=['POST'])
@people_bp.route('/persons/<person_id>/not-face', methods=['POST'])
def mark_not_face(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    face_id = str(data.get('faceId') or '').strip()
    if not face_id:
        return app.jsonify({'error': 'faceId required'}), 400
    result = app._mark_face_not_a_face(user_id, person_id, face_id)
    status = int(result.pop('status', 200))
    return app.jsonify(result), status

@people_bp.route('/api/persons/<person_id>/separate', methods=['POST'])
def separate_face(person_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    face_id = data.get('faceId')
    if not face_id:
        return app.jsonify({'error': 'faceId required'}), 400

    result = app._split_face_into_new_person(user_id, person_id, str(face_id))
    status = int(result.pop('status', 200))
    return app.jsonify(result), status

@people_bp.route('/api/faces/delete', methods=['POST'])
def delete_faces():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._people_features_available():
        return app.jsonify({'error': 'People features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    face_ids = data.get('faceIds', [])
    if not isinstance(face_ids, list):
        return app.jsonify({'error': 'faceIds must be a list'}), 400
    result = app._delete_faces_bulk(user_id, [str(fid or '') for fid in face_ids])
    status = int(result.pop('status', 200))
    return app.jsonify({'success': len(result.get('errors') or []) == 0, **result}), status

def _no_faces_accepted_reason(rejected, suspicious, stale_version, no_embedding):
    """Names what is actually keeping every face out of clustering, biggest bucket first."""
    def faces(count, plural, singular):
        return f'{count} face {singular}' if count == 1 else f'{count} faces {plural}'

    reasons = sorted(
        [
            (no_embedding, faces(
                no_embedding,
                'have no embedding yet, so they cannot be clustered; reprocess their photos',
                'has no embedding yet, so it cannot be clustered; reprocess its photo',
            )),
            (suspicious, faces(suspicious, 'are held back as suspicious', 'is held back as suspicious')),
            (stale_version, faces(stale_version, 'have an out-of-date embedding version', 'has an out-of-date embedding version')),
            (rejected, faces(rejected, 'were rejected', 'was rejected')),
        ],
        key=lambda item: item[0], reverse=True,
    )
    return 'No face can be clustered: ' + '; '.join(text for count, text in reasons if count) + '.'


@people_bp.route('/api/people/diagnostic', methods=['GET'])
def people_diagnostic():
    """Diagnostic endpoint: why aren't faces clustering into people?"""
    try:
        user_id, error = app._require_user_id()
        if error:
            return error
        if not app._people_features_available():
            return app.jsonify({'error': 'People features not configured'}), 503

        # Fetch all faces and people
        try:
            faces = list(app.face_table_client.query_entities(f"PartitionKey eq '{app._escape_odata(user_id)}'")) if app.face_table_client else []
        except Exception:
            faces = []
        try:
            people = list(app.person_table_client.query_entities(f"PartitionKey eq '{app._escape_odata(user_id)}'")) if app.person_table_client else []
        except Exception:
            people = []

        # Analyze face clustering eligibility
        total_faces = len(faces)
        accepted_faces = 0
        rejected_faces = 0
        suspicious_faces = 0
        low_confidence_faces = 0
        stale_embedding_version_faces = 0
        no_embedding_faces = 0
        unassigned_faces = 0
        confirmed_faces = 0

        allowed_versions = app._face_embedding_allowed_versions()

        for face in faces:
            if app._face_is_rejected(face):
                rejected_faces += 1
                continue
            if app._face_is_suspicious(face):
                suspicious_faces += 1
                continue
            if not app._face_embedding_allowed_for_clustering(face):
                stale_embedding_version_faces += 1
                continue
            emb = app._face_embedding_from_entity(face)
            if not emb:
                no_embedding_faces += 1
                continue
            if app._coerce_bool(face.get('confirmedByUser', False)):
                confirmed_faces += 1
            if not str(face.get('personId') or '').strip():
                unassigned_faces += 1
            accepted_faces += 1

        # Check for active clustering job
        active_job = app._has_active_clustering_job(user_id)

        # Check configuration
        clustering_available = app.clustering_queue_client is not None

        return app.jsonify({
            'totalFaces': total_faces,
            'acceptedForClustering': accepted_faces,
            'rejectedFaces': rejected_faces,
            'suspiciousFaces': suspicious_faces,
            'lowConfidenceFaces': low_confidence_faces,
            'staleEmbeddingVersionFaces': stale_embedding_version_faces,
            'noEmbeddingFaces': no_embedding_faces,
            'unassignedFaces': unassigned_faces,
            'confirmedFaces': confirmed_faces,
            'totalPeople': len(people),
            'clusteringConfiguration': {
                'clusteringQueueAvailable': clustering_available,
                'activeClusteringJob': active_job,
                'allowedEmbeddingVersions': list(allowed_versions),
                'clusteringEps': app.PEOPLE_CLUSTER_EPS,
                'clusteringPreset': app.PEOPLE_CLUSTER_PRESET,
            },
            'recommendation': (
                'No faces detected.' if total_faces == 0
                else _no_faces_accepted_reason(
                    rejected_faces, suspicious_faces, stale_embedding_version_faces, no_embedding_faces,
                ) if accepted_faces == 0
                else 'Clustering queue not available; check the clustering queue configuration.' if not clustering_available
                else 'Trigger clustering with POST /api/people/assign-unclustered.' if unassigned_faces > 0 or len(people) == 0
                else f'All {accepted_faces} faces already assigned to people.'
            ),
        })
    except Exception as exc:
        app.app.logger.exception('People diagnostic failed')
        return app.jsonify({'error': 'Diagnostic failed'}), 500

@people_bp.route('/api/people/assign-unclustered', methods=['POST'])
@people_bp.route('/people/assign-unclustered', methods=['POST'])
def assign_unclustered_people():
    try:
        user_id, error = app._require_user_id()
        if error:
            return error
        if not app._people_features_available():
            return app.jsonify({'error': 'People features not configured'}), 503
        return app.jsonify(app._assign_unclustered_faces(user_id))
    except Exception as exc:
        app.app.logger.exception('Assign unclustered faces route failed')
        return app.jsonify({'error': 'Assign unclustered faces failed'}), 500
