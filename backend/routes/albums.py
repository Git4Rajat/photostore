"""Blueprint: albums routes, extracted from app.py.

Auto-extracted 2026-09-15 as part of the backend modularity pass -- shared
helpers/caches/table clients stay in app.py (imported as `app` and referenced
as app.<name> throughout, matching the exact late-binding lookup semantics
the code relied on when these functions lived in app.py directly, so
test-time monkeypatching of app.<name> globals still works unchanged).
"""
from flask import Blueprint
from azure.core.exceptions import HttpResponseError, ServiceRequestError, ServiceResponseError

import app

albums_bp = Blueprint('albums', __name__)

def _existing_photos(user_id, names):
    """{name: row-or-None}-style existence for the photos being added. The library database answers for
    nearly all of them in a few SQL lookups (adding 15,000 photos used to be ~1,000 scattered table
    queries); only names it does not know yet (a photo uploaded seconds ago) are checked in the table."""
    names = list(dict.fromkeys(names))
    known = set()
    db = None
    try:
        db = app._open_library_db(user_id)
        if db is not None:
            known = db.existing_filenames(names)
    except Exception:
        known = set()
    result = {name: True for name in known}
    remaining = [n for n in names if n not in known]
    if remaining:
        result.update(app._get_metadata_entities(user_id, remaining, point_reads=True))
    return result


@albums_bp.route('/albums/delete-multiple', methods=['POST'])
@albums_bp.route('/api/albums/delete-multiple', methods=['POST'])
def delete_multiple_albums_people():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_feature_available():
        return app.jsonify({'error': 'Albums/people features not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    album_ids = data.get('albumIds', [])
    person_ids = data.get('personIds', [])
    if not isinstance(album_ids, list) or not isinstance(person_ids, list):
        return app.jsonify({'error': 'albumIds and personIds must be lists'}), 400

    deleted_albums = []
    album_errors = []
    deleted_persons = []
    person_errors = []
    updated_files = []

    for album_id in album_ids:
        try:
            existing = app._load_album_entity(user_id, str(album_id), strict=True)
        except Exception:
            app.app.logger.warning('Album delete lookup failed for %s/%s', user_id, album_id, exc_info=True)
            album_errors.append({'albumId': album_id, 'error': 'lookup failed'})
            continue
        if not existing:
            album_errors.append({'albumId': album_id, 'error': 'Not found'})
            continue
        try:
            existing['deleted'] = True
            existing['deletedAt'] = app.datetime.now(app.timezone.utc).isoformat()
            old_token = str(existing.get('publicToken') or '')
            app._save_album_entity(existing)
            deleted_albums.append(album_id)
            if old_token:
                app._delete_album_token_index(old_token)
        except Exception as exc:
            app.app.logger.warning('Album delete failed for %s: %s', album_id, exc)
            album_errors.append({'albumId': album_id, 'error': 'delete failed'})

    if person_ids:
        person_set = set(str(pid) for pid in person_ids)
        for pid in list(person_set):
            try:
                app.person_table_client.delete_entity(partition_key=user_id, row_key=pid)
                deleted_persons.append(pid)
            except Exception as exc:
                app.app.logger.warning('Person delete failed for %s: %s', pid, exc)
                person_errors.append({'personId': pid, 'error': 'delete failed'})

        try:
            rows = list(app.metadata_table_client.query_entities(f"PartitionKey eq '{app._escape_odata(user_id)}'"))
        except Exception:
            rows = []

        for row in rows:
            try:
                people_ids = app.json.loads(row.get('peopleIds', '[]') or '[]')
            except Exception:
                people_ids = []
            updated = [pid for pid in people_ids if pid not in person_set]
            if updated != people_ids:
                row['peopleIds'] = app.json.dumps(updated)
                try:
                    app.metadata_table_client.upsert_entity(row)
                    updated_files.append(row.get('RowKey'))
                except Exception:
                    pass

    return app.jsonify({
        'deletedAlbums': deleted_albums,
        'albumErrors': album_errors,
        'deletedPersonIds': deleted_persons,
        'personErrors': person_errors,
        'updatedFiles': updated_files,
        'success': len(album_errors) == 0 and len(person_errors) == 0,
    })

@albums_bp.route('/api/albums/index', methods=['GET'])
def albums_index():
    # Hands the browser a direct SAS URL to the per-user albums-index blob
    # ({albumId, name, photoCount, coverFilename, updatedAt, filenames} for
    # every album) -- see localAlbumsIndex.ts on the frontend, which
    # downloads this once per session and uses it to render the Albums list
    # (cover picked from the already-built sort index, not a fresh
    # whole-library scan -- see _pick_album_cover_filename in
    # storage_utils.py) and to open an album (filenames read straight from
    # the blob, full photo data resolved via the existing
    # /api/photos/lookup-batch, instead of the sequential per-photo
    # point-read GET /albums/<id> does). Own manifest/dirty-cycle -- see
    # get_user_albums_index's module comment in storage_utils.py.
    #
    # allow_sync_build=False + 200 (not 503) on unavailable: same fix as
    # photos_sort_index (see that route's comment) -- this gates the Albums
    # list's initial load, so it must never block on a cold full build, and a
    # 503 would hit httpClient.ts's cold-start retry loop before the
    # frontend's fallback-to-GET-/albums path ever got a chance to run.
    user_id, error = app._require_user_id()
    if error:
        return error
    try:
        albums_index_data = app.get_user_albums_index(user_id, allow_refresh=True, allow_sync_build=False)
    except Exception:
        albums_index_data = None
    if albums_index_data is None:
        return app.jsonify({'available': False})
    try:
        container_name, blob_name = app.get_albums_index_blob_location(user_id)
        index_url, expires_at = app._create_stable_read_sas_url(container_name, blob_name)
    except Exception:
        app.app.logger.exception('Failed to mint albums index SAS URL for %s', user_id)
        return app.jsonify({'available': False})
    return app.jsonify({
        'available': True,
        'indexUrl': index_url,
        'expiresAt': expires_at,
        'sourceVersion': albums_index_data.get('source_version'),
        'updatedAt': albums_index_data.get('updated_at'),
    })

@albums_bp.route('/albums', methods=['GET'])
@albums_bp.route('/api/albums', methods=['GET'])
def list_albums():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    try:
        rows = list(app.albums_table_client.query_entities(f"PartitionKey eq '{app._escape_odata(user_id)}'"))
    except Exception:
        rows = []
    albums = []
    for row in rows:
        if app._coerce_bool(row.get('deleted')):
            continue
        cover = app._album_cover_thumbnail_url(user_id, app.album_store.sample(row, 50), row)
        albums.append(app._album_entity_to_payload(row, cover_thumbnail_url=cover))
    return app.jsonify({'albums': albums})

@albums_bp.route('/albums', methods=['POST'])
@albums_bp.route('/api/albums', methods=['POST'])
def create_album():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    data = app.request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return app.jsonify({'error': 'Album name is required'}), 400
    album_id = str(app.uuid.uuid4())
    now = app.datetime.now(app.timezone.utc).isoformat()
    entity = {
        'PartitionKey': user_id,
        'RowKey': album_id,
        'name': name,
        'filenames': app.json.dumps([]),
        'createdAt': now,
        'updatedAt': now,
        'isPublic': False,
        'publicToken': '',
        'publicExpiresAt': '',
        'accessCode': '',
    }
    app._save_album_entity(entity)
    return app.jsonify({'album': app._album_entity_to_payload(entity)})

@albums_bp.route('/albums/<album_id>', methods=['GET'])
@albums_bp.route('/api/albums/<album_id>', methods=['GET'])
def get_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    # Only a genuinely absent/deleted row may produce a 404: clients retain
    # that result as deletion evidence across index refreshes and reloads.
    try:
        entity = app._load_album_entity(user_id, album_id, strict=True)
    except (ServiceRequestError, ServiceResponseError):
        app.app.logger.warning('Album source temporarily unavailable for %s/%s', user_id, album_id, exc_info=True)
        return app.jsonify({'error': 'Album temporarily unavailable'}), 503
    except HttpResponseError as error:
        status = error.status_code
        if status and 400 <= status < 500 and status not in (404, 408, 429):
            return app.jsonify({'error': 'Album request rejected'}), status
        app.app.logger.warning('Album storage read failed for %s/%s', user_id, album_id, exc_info=True)
        return app.jsonify({'error': 'Album temporarily unavailable'}), 503
    except ValueError:
        return app.jsonify({'error': 'Invalid album request'}), 400
    except Exception:
        app.app.logger.exception('Unexpected album source read failure for %s/%s', user_id, album_id)
        return app.jsonify({'error': 'Failed to load album'}), 500
    if not entity or app._coerce_bool(entity.get('deleted')):
        return app.jsonify({'error': 'Album not found'}), 404
    cover = app._album_cover_thumbnail_url(user_id, app.album_store.sample(entity, 50), entity)
    payload = app._album_entity_to_payload(entity, cover_thumbnail_url=cover)
    # Optional paging: ?offset=&limit= returns just that window of the album (in album order), so a
    # big album opens on its first screenful instead of after every photo has been looked up.
    # Without ``limit`` the whole album is returned, as before.
    try:
        offset = max(0, int(app.request.args.get('offset', 0)))
        limit = int(app.request.args.get('limit', 0))
    except ValueError:
        return app.jsonify({'error': 'Invalid paging parameters.'}), 400
    app.g.direct_media = app.request.args.get('directMedia') in ('1', 'true')   # thumbnail blob names, no per-photo URLs
    window, total = app.album_store.page(entity, offset, limit)
    photos = app._load_photos_for_filenames(user_id, window)
    response = {'album': payload, 'photos': photos, 'total': total, 'offset': offset}
    if limit > 0:
        response['hasMore'] = offset + limit < total
    return app.jsonify(response)

_ALBUM_ADD_ATTEMPTS = 5


def add_photos_now(user_id, album_id, filenames, entity=None):
    """Add photos to an album. The route and the queued job both run this. Returns (body, status)."""
    entity = entity or app._load_album_entity(user_id, album_id)
    if not entity:
        return {'error': 'Album not found'}, 404

    candidates = []
    errors = []
    valid = []
    for filename in filenames:
        safe = app._validate_media_filename(str(filename))
        if not safe:
            errors.append(f'{filename}: Invalid filename')
        else:
            valid.append((filename, safe))
    # Existence is checked for the whole selection in a few batched queries (it was one sequential
    # point read per photo: minutes, and a request timeout, for a few thousand photos).
    exists = _existing_photos(user_id, [safe for _, safe in valid])
    for filename, safe in valid:
        if not exists.get(safe):
            errors.append(f'{filename}: Not found')
            continue
        candidates.append(safe)

    # An inline album keeps its whole photo list in this one row, so a concurrent add that saved
    # unconditionally would overwrite the other's photos. Save against the loaded ETag and, on a
    # conflict, re-read and re-merge. Table-backed albums store one row per photo (nothing is lost
    # there) and promotion rewrites the layout, so both keep the unconditional save below.
    for _ in range(_ALBUM_ADD_ATTEMPTS):
        try:
            added = app.album_store.add(entity, candidates)
        except app.album_store.AlbumTooLarge as exc:
            return {'error': str(exc), 'code': 'album_too_large'}, 413
        entity['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
        if app.album_store.is_table_backed(entity):
            app._save_album_entity(entity)
            break
        if app._save_album_entity_if_unchanged(entity):
            break
        entity = app._load_album_entity(user_id, album_id)
        if not entity:
            return {'error': 'Album not found'}, 404
    else:
        return {'error': 'Album is being updated; please retry'}, 409
    return {'success': True, 'added': added, 'errors': errors, 'album': app._album_entity_to_payload(entity)}, 200


@albums_bp.route('/albums/<album_id>/photos/add', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/photos/add', methods=['POST'])
def add_photos_to_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    entity = app._load_album_entity(user_id, album_id)
    if not entity:
        return app.jsonify({'error': 'Album not found'}), 404
    data = app.request.get_json(silent=True) or {}
    filenames = data.get('filenames', [])
    if not isinstance(filenames, list):
        return app.jsonify({'error': 'filenames must be a list'}), 400

    if len(filenames) > app.BULK_MUTATION_MAX_ITEMS:
        return app.jsonify({
            'error': f'Too many photos; maximum is {app.BULK_MUTATION_MAX_ITEMS}',
            'success': False,
        }), 413
    if len(filenames) >= app.ALBUM_ADD_ASYNC_THRESHOLD:
        queued = app._enqueue_album_add_job(user_id, album_id, [str(f) for f in filenames])
        if queued.get('status') != 'queued':
            return app.jsonify({'error': 'Could not queue the album update', **queued, 'success': False}), 503
        return app.jsonify({**queued, 'accepted': len(filenames), 'added': [], 'errors': [], 'success': True}), 202

    body, status = add_photos_now(user_id, album_id, filenames, entity)
    response = app.jsonify(body)
    return response if status == 200 else (response, status)

@albums_bp.route('/albums/<album_id>/photos/remove', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/photos/remove', methods=['POST'])
def remove_photos_from_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    entity = app._load_album_entity(user_id, album_id)
    if not entity:
        return app.jsonify({'error': 'Album not found'}), 404
    data = app.request.get_json(silent=True) or {}
    filenames = data.get('filenames', [])
    if not isinstance(filenames, list):
        return app.jsonify({'error': 'filenames must be a list'}), 400

    removed = app.album_store.remove(entity, [str(f) for f in filenames])
    entity['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
    app._save_album_entity(entity)
    return app.jsonify({'success': True, 'removed': removed, 'album': app._album_entity_to_payload(entity)})

@albums_bp.route('/albums/<album_id>/rename', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/rename', methods=['POST'])
def rename_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    entity = app._load_album_entity(user_id, album_id)
    if not entity or app._coerce_bool(entity.get('deleted')):
        return app.jsonify({'error': 'Album not found'}), 404
    data = app.request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return app.jsonify({'error': 'Album name is required'}), 400
    entity['name'] = name
    entity['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
    app._save_album_entity(entity)
    return app.jsonify({'album': app._album_entity_to_payload(entity)})

@albums_bp.route('/albums/<album_id>/delete', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/delete', methods=['POST'])
def delete_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    existing = app._load_album_entity(user_id, album_id)
    if not existing:
        return app.jsonify({'error': 'Album not found'}), 404
    try:
        old_token = str(existing.get('publicToken') or '')
        existing['deleted'] = True
        existing['deletedAt'] = app.datetime.now(app.timezone.utc).isoformat()
        app._save_album_entity(existing)
    except Exception:
        app.app.logger.exception('delete_album failed')
        return app.jsonify({'error': 'Internal server error'}), 500
    if old_token:
        app._delete_album_token_index(old_token)
    return app.jsonify({'success': True})

@albums_bp.route('/albums/trash', methods=['GET'])
@albums_bp.route('/api/albums/trash', methods=['GET'])
def list_trashed_albums():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    try:
        rows = list(app.albums_table_client.query_entities(f"PartitionKey eq '{app._escape_odata(user_id)}'"))
    except Exception:
        rows = []
    trashed = [row for row in rows if app._coerce_bool(row.get('deleted'))]
    trashed.sort(key=lambda row: str(row.get('deletedAt') or ''), reverse=True)
    albums = [app._album_entity_to_payload(row) for row in trashed]
    return app.jsonify({'albums': albums, 'total': len(albums), 'retentionDays': app.TRASH_RETENTION_DAYS})

@albums_bp.route('/albums/<album_id>/restore', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/restore', methods=['POST'])
def restore_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    entity = app._load_album_entity(user_id, album_id)
    if not entity or not app._coerce_bool(entity.get('deleted')):
        return app.jsonify({'error': 'Album not found in trash'}), 404
    entity['deleted'] = False
    entity['deletedAt'] = ''
    entity['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
    app._save_album_entity(entity)
    return app.jsonify({'album': app._album_entity_to_payload(entity)})

@albums_bp.route('/albums/<album_id>/purge', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/purge', methods=['POST'])
def purge_album(album_id: str):
    """Delete forever -- only meaningful for an already-trashed album, but
    doesn't strictly require it (same shape as /photos/trash/purge)."""
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    existing = app._load_album_entity(user_id, album_id)
    if not existing:
        return app.jsonify({'error': 'Album not found'}), 404
    if not app._hard_delete_album_now(user_id, album_id, existing=existing):
        return app.jsonify({'error': 'Internal server error'}), 500
    return app.jsonify({'success': True})

def _resolve_existing_members(existing, filenames):
    """An album that counts photos but whose member rows are gone (a creation that died after its row
    was saved, or whose members were swept) opens empty and, being named, is skipped by every later
    smart-album request. Re-attach its members from the rule's current matches instead."""
    if not existing or not filenames:
        return
    try:
        if app.album_store.members_intact(existing, filenames):
            return
        app.album_store.set_all(existing, filenames)
        existing['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
        app._save_album_entity(existing)
    except Exception:
        app.app.logger.warning('Could not restore the members of smart album %s', existing.get('RowKey'), exc_info=True)


def create_smart_album_now(user_id, rule_name):
    """Create one smart album for the rule. The route and the queued job both run this. Returns (body, status)."""
    requested_rule = str(rule_name or 'recent-upload').strip().lower()
    rule = app.SMART_ALBUM_RULES.get(requested_rule)
    if not rule:
        return {
            'error': 'Invalid smart album rule',
            'rules': sorted(set(app.SMART_ALBUM_RULES.values())),
        }, 400

    # Read the library from the local search database (disk) when this replica has a current
    # one: grouping 130k photos straight off the table took ~200 s and held a web thread the
    # whole time. Without a database yet, fall back to the streamed table scan.
    import search_db
    try:
        db = search_db.open_database(user_id)
    except Exception:
        app.app.logger.exception('Could not open the library database for smart albums')
        db = None
    if db is not None:
        metadata_rows = db.iter_smart_rows()
    else:
        try:
            # Streamed, narrow projection: the rules loop over the rows once.
            metadata_rows = app._iter_metadata_rows_for_user(
                user_id, select=app.SMART_ALBUM_SELECT, purpose='albums.smart_create',
            )
        except Exception as exc:
            app.app.logger.exception('Smart album metadata read failed')
            return {'error': 'Unable to read photo metadata.'}, 503

    try:
        existing_rows = list(app.albums_table_client.query_entities(f"PartitionKey eq '{app._escape_odata(user_id)}'"))
    except Exception:
        existing_rows = []

    existing_names = {row.get('name') for row in existing_rows if row.get('name')}
    existing_by_name = {row.get('name'): row for row in existing_rows
                        if row.get('name') and not app._coerce_bool(row.get('deleted', False))}
    try:
        candidates = app._smart_album_candidates(user_id, rule, metadata_rows)
    except Exception:
        # The scan is lazy, so a storage failure surfaces here, not at the query.
        app.app.logger.exception('Smart album metadata read failed')
        return {'error': 'Unable to read photo metadata.'}, 503

    for candidate in candidates:
        name = candidate.get('name') or ''
        filenames, truncated = list(candidate.get('filenames') or []), False
        if name in existing_names:
            _resolve_existing_members(existing_by_name.get(name), filenames)
            continue
        album_id = str(app.uuid.uuid4())
        now = app.datetime.now(app.timezone.utc).isoformat()
        entity = {
            'PartitionKey': user_id,
            'RowKey': album_id,
            'name': name,
            'createdAt': now,
            'updatedAt': now,
            'isPublic': False,
            'publicToken': '',
            'publicExpiresAt': '',
            'accessCode': '',
        }
        if rule == 'person':
            # Stamps a live rule so later merges/renames/clustering keep this
            # album's membership following the person instead of it staying
            # the one-time snapshot every other smart-album type still is.
            entity['ruleType'] = 'person'
            entity['rulePersonId'] = candidate.get('personId') or ''
            entity['ruleLabelSnapshot'] = candidate.get('personLabel') or ''
        try:
            app.album_store.set_all(entity, filenames)
        except app.album_store.AlbumTooLarge:
            filenames, truncated = app.album_store.fit(filenames)     # no members table: keep what fits
            app.album_store.write_filenames(entity, filenames)
            app.album_store.choose_cover(entity, filenames)
        app._save_album_entity(entity)
        payload = app._album_entity_to_payload(entity)
        # `count` is the number of albums made (always 1); `photoCount` is what the user sees.
        response = {'count': 1, 'photoCount': len(filenames), 'rule': rule, 'album': payload}
        if truncated:
            response['message'] = (f'This group is larger than one album can hold; the first {len(filenames)} '
                                   'photos were added.')
        return response, 200

    return {
        'count': 0,
        'rule': rule,
        'album': None,
        'message': 'No new matching smart album could be created for this rule.',
    }, 200


@albums_bp.route('/albums/autocreate', methods=['POST'])
@albums_bp.route('/api/albums/autocreate', methods=['POST'])
def autocreate_albums():
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503

    data = app.request.get_json(silent=True) or {}
    rule_name = str(data.get('rule') or 'recent-upload').strip().lower()
    rule = app.SMART_ALBUM_RULES.get(rule_name)
    if not rule:
        body, status = create_smart_album_now(user_id, rule_name)
        return app.jsonify(body), status
    # The rule scans the whole library, so the worker runs it. One rule runs once at a time.
    queued = app._enqueue_smart_album_job(user_id, rule)
    if queued.get('status') != 'queued':
        return app.jsonify({'error': 'Could not queue the smart album', **queued, 'success': False}), 503
    return app.jsonify({**queued, 'accepted': 1, 'count': 0, 'album': None}), 202

@albums_bp.route('/albums/<album_id>/share', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/share', methods=['POST'])
def share_album(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    entity = app._load_album_entity(user_id, album_id)
    if not entity or app._coerce_bool(entity.get('deleted')):
        return app.jsonify({'error': 'Album not found'}), 404

    data = app.request.get_json(silent=True) or {}
    enabled = app._coerce_bool(data.get('enabled', True))
    expires_in_days = int(data.get('expiresInDays', 0) or 0)
    # Lets the web app change the access code without touching the link's
    # expiry. It still sends expiresInDays as a fallback for older servers.
    keep_expiry = app._coerce_bool(data.get('keepExpiry', False))
    access_code = (data.get('accessCode') or '').strip()
    clear_access_code = app._coerce_bool(data.get('clearAccessCode', False))
    if access_code and not clear_access_code and len(access_code) < app.MIN_ALBUM_ACCESS_CODE_LENGTH:
        return app.jsonify({'error': f'Access code must be at least {app.MIN_ALBUM_ACCESS_CODE_LENGTH} characters.'}), 400

    old_token = str(entity.get('publicToken') or '')
    entity['isPublic'] = enabled
    if enabled and not entity.get('publicToken'):
        entity['publicToken'] = str(app.uuid.uuid4())
    if not enabled:
        entity['publicToken'] = ''

    if old_token and old_token != entity.get('publicToken'):
        app._delete_album_token_index(old_token)
    new_token = str(entity.get('publicToken') or '')
    if new_token:
        app._store_album_token_index(new_token, user_id, album_id)

    if keep_expiry:
        pass
    elif expires_in_days > 0:
        expires = app.datetime.now(app.timezone.utc) + app.timedelta(days=expires_in_days)
        entity['publicExpiresAt'] = expires.isoformat()
    else:
        entity['publicExpiresAt'] = ''

    if clear_access_code:
        entity['accessCode'] = ''
    elif access_code:
        entity['accessCode'] = app._hash_album_access_code(access_code)

    entity['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
    app._save_album_entity(entity)
    app._publish_share_snapshot_shell(entity)
    return app.jsonify({'album': app._album_entity_to_payload(entity)})

@albums_bp.route('/albums/<album_id>/revoke', methods=['POST'])
@albums_bp.route('/api/albums/<album_id>/revoke', methods=['POST'])
def revoke_album_share(album_id: str):
    user_id, error = app._require_user_id()
    if error:
        return error
    if not app._albums_table_available():
        return app.jsonify({'error': 'Albums not configured'}), 503
    entity = app._load_album_entity(user_id, album_id)
    if not entity or app._coerce_bool(entity.get('deleted')):
        return app.jsonify({'error': 'Album not found'}), 404

    old_token = str(entity.get('publicToken') or '')
    entity['isPublic'] = False
    entity['publicToken'] = ''
    entity['publicExpiresAt'] = ''
    entity['accessCode'] = ''
    entity['updatedAt'] = app.datetime.now(app.timezone.utc).isoformat()
    app._save_album_entity(entity)
    if old_token:
        app._delete_album_token_index(old_token)
    return app.jsonify({'album': app._album_entity_to_payload(entity)})
