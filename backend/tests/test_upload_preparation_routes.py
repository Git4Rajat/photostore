from types import SimpleNamespace

import pytest

import app
from routes import upload


@pytest.fixture
def context(monkeypatch):
    events = []
    monkeypatch.setattr(app, '_require_library_context', lambda *args, **kwargs: ('account', 'library', None))
    monkeypatch.setattr(app, '_require_user_id', lambda: ('library', None))
    monkeypatch.setattr(app, '_library_cleanup_block_reason', lambda *_: None)
    for name in ('_mark_fresh_upload_activity', '_mark_upload_activity_heartbeat', '_invalidate_metadata_scan_cache',
                 '_queue_people_clustering_after_face_processing', 'enqueue_index_build'):
        monkeypatch.setattr(app, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(app, '_update_metadata_entity_fields', lambda *args: events.append('stamp'))
    monkeypatch.setattr(app, '_validate_client_blob_name', lambda value: value)
    monkeypatch.setattr(app, 'blob_service_client', SimpleNamespace(get_blob_client=lambda **kwargs:
        SimpleNamespace(get_blob_properties=lambda: SimpleNamespace(size=100))))
    monkeypatch.setattr(app, 'metadata_table_client', SimpleNamespace(get_entity=lambda **kwargs: {}))
    monkeypatch.setattr(app, 'finalize_uploaded_file', lambda *args, **kwargs: (events.append('original') or [], 'renamed.cr3'))
    monkeypatch.setattr(app, 'apply_client_processing_results_for_file', lambda *args, **kwargs: events.append('assets') or {})
    monkeypatch.setattr(upload, 'stamp_candidate', lambda *args: events.append(('packet', args[2], args[4])))
    monkeypatch.setattr(app, '_queue_upload_processing', lambda *args: events.append('queue'))
    return events


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('asset', ['preview', 'thumbnail'])
def test_assets_and_candidate_are_applied_before_queue_even_after_rename(context, batch, asset):
    item = {'filename': 'photo.cr3', 'blobName': 'physical', 'uploadId': 'id', 'totalSize': 100, 'sha256': 'a' * 64,
            'clientProcessing': {asset: {'alreadyUploaded': True}}, 'clientMetadata': {'version': 1}}
    with app.app.test_request_context('/upload/finalize-batch' if batch else '/upload/finalize', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.finalize_upload_batch() if batch else upload.finalize_direct_upload()
    assert response.status_code == 200
    assert context.index('original') < context.index('assets') < context.index(('packet', 'renamed.cr3', 'physical')) < context.index('queue')


@pytest.mark.parametrize('batch', [False, True])
def test_bad_packet_does_not_fail_original_finalization(context, monkeypatch, batch):
    monkeypatch.setattr(upload, 'stamp_candidate', lambda *args: (_ for _ in ()).throw(ValueError('bad packet')))
    item = {'filename': 'photo.cr3', 'blobName': 'physical', 'totalSize': 100, 'clientMetadata': {'bad': True}}
    with app.app.test_request_context('/upload/finalize-batch' if batch else '/upload/finalize', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.finalize_upload_batch() if batch else upload.finalize_direct_upload()
    assert response.status_code == 200
    assert 'queue' in context


@pytest.mark.parametrize('batch', [False, True])
def test_receipt_reaches_both_finalize_routes_before_enqueue(context, monkeypatch, batch):
    from unittest.mock import Mock
    receipt = Mock(side_effect=lambda *args, **kwargs: context.append('receipt'))
    monkeypatch.setattr(upload, 'record_receipt', receipt)
    item = {'filename': 'photo.cr3', 'blobName': 'physical', 'totalSize': 100,
            'preparationReport': {'version': 1, 'assets': {}}}
    with app.app.test_request_context('/upload/finalize-batch' if batch else '/upload/finalize', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.finalize_upload_batch() if batch else upload.finalize_direct_upload()
    assert response.status_code == 200
    assert receipt.call_args.args[2] == 'renamed.cr3'
    assert receipt.call_args.args[3]['preparationReport'] == item['preparationReport']
    assert context.index('receipt') < context.index('queue')


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('filename', ['photo.cr3', 'photo.webp'])
def test_metadata_sas_is_capability_gated(context, monkeypatch, enabled, batch, filename):
    monkeypatch.setenv('BROWSER_UPLOAD_PREPARATION', str(enabled).lower())
    monkeypatch.setattr(app, '_cleanup_failed_upload', lambda *_: None)
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blob', lambda *args, **kwargs: 'physical')
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blobs_batch', lambda *args: {filename: 'physical'})
    monkeypatch.setattr(app, '_create_direct_upload_blob_url', lambda name: ('original-url', 'expiry'))
    urls = []
    monkeypatch.setattr(app, '_create_direct_thumbnail_upload_blob_url', lambda name: (urls.append(name) or 'url-' + name, 'expiry'))
    item = {'filename': filename, 'totalSize': 100, 'sha256': 'a' * 64, 'directToBlob': True, 'includePreview': True, 'includeMetadata': True}
    with app.app.test_request_context('/upload/init-batch' if batch else '/upload/init', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.init_upload_batch() if batch else upload.init_upload()
    value = response.get_json()['results'][0] if batch else response.get_json()
    assert value['uploadPreparationEnabled'] is enabled
    assert value['metadataBlobUrl'] == ('url-metadata/physical.bin' if enabled else None)
    assert ('metadata/physical.bin' in urls) is enabled


@pytest.mark.parametrize('batch', [False, True])
def test_thumbnail_target_is_offered_without_preview_target(context, monkeypatch, batch):
    monkeypatch.setenv('BROWSER_UPLOAD_PREPARATION', 'true')
    monkeypatch.setattr(app, '_cleanup_failed_upload', lambda *_: None)
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blob', lambda *args, **kwargs: 'physical')
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blobs_batch', lambda *args: {'photo.heic': 'physical'})
    monkeypatch.setattr(app, '_create_direct_upload_blob_url', lambda name: ('original-url', 'expiry'))
    monkeypatch.setattr(app, '_create_direct_thumbnail_upload_blob_url', lambda name: ('url-' + name, 'expiry'))
    item = {'filename': 'photo.heic', 'totalSize': 100, 'directToBlob': True}
    with app.app.test_request_context('/upload/init-batch' if batch else '/upload/init', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.init_upload_batch() if batch else upload.init_upload()
    assert response.status_code == 200
    value = response.get_json()['results'][0] if batch else response.get_json()
    assert value['uploadPreparationEnabled'] is True
    assert value['thumbnailBlobUrl'] == 'url-physical'
    assert value['previewBlobUrl'] is None


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('valid', [False, True])
def test_video_metadata_is_applied_inline_and_bad_packet_does_not_reject_original(context, monkeypatch, batch, valid):
    import video_metadata
    monkeypatch.setenv('BROWSER_UPLOAD_PREPARATION', 'false')
    monkeypatch.setattr(app, 'finalize_uploaded_file', lambda *_, **__: (context.append('original') or [], 'clip.mp4'))
    def apply(*_):
        context.append('video_metadata')
        if not valid:
            raise ValueError('Invalid video metadata candidate')
        return {'exif_status': 'done'}
    monkeypatch.setattr(video_metadata, 'apply_browser_video_metadata', apply)
    receipts = []
    monkeypatch.setattr(upload, 'record_receipt', lambda *args, **kwargs: receipts.append(kwargs))
    item = {'filename': 'clip.mp4', 'blobName': 'physical', 'totalSize': 100, 'sha256': 'a' * 64, 'clientMetadata': {'version': 1}}
    with app.app.test_request_context('/upload/finalize-batch' if batch else '/upload/finalize', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.finalize_upload_batch() if batch else upload.finalize_direct_upload()
    value = response.get_json()['results'][0] if batch else response.get_json()
    assert value['complete'] is True
    assert receipts[0]['packet_accepted'] is valid
    assert context.index('original') < context.index('video_metadata') < context.index('queue')


@pytest.mark.parametrize('inline', [False, True])
@pytest.mark.parametrize('batch', [False, True])
def test_initiate_offers_inline_packet_only_when_switched_on(context, monkeypatch, inline, batch):
    from upload_metadata import INLINE_MAX_BYTES
    monkeypatch.setenv('BROWSER_UPLOAD_PREPARATION', 'true')
    monkeypatch.setenv('UPLOAD_METADATA_INLINE_ENABLED', str(inline).lower())
    monkeypatch.setattr(app, '_cleanup_failed_upload', lambda *_: None)
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blob', lambda *args, **kwargs: 'physical')
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blobs_batch', lambda *args: {'photo.jpg': 'physical'})
    monkeypatch.setattr(app, '_create_direct_upload_blob_url', lambda name: ('original-url', 'expiry'))
    monkeypatch.setattr(app, '_create_direct_thumbnail_upload_blob_url', lambda name: ('url-' + name, 'expiry'))
    item = {'filename': 'photo.jpg', 'totalSize': 100, 'sha256': 'a' * 64, 'directToBlob': True, 'includeMetadata': True}
    with app.app.test_request_context('/upload/init-batch' if batch else '/upload/init', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.init_upload_batch() if batch else upload.init_upload()
    value = response.get_json()['results'][0] if batch else response.get_json()
    assert value['metadataInlineMaxBytes'] == (INLINE_MAX_BYTES if inline else 0)
    assert value['metadataBlobUrl'] == 'url-metadata/physical.bin'   # blob path stays available for big packets
def _init(batch, item):
    with app.app.test_request_context('/upload/init-batch' if batch else '/upload/init', method='POST',
                                     json={'files': [item]} if batch else item):
        response = upload.init_upload_batch() if batch else upload.init_upload()
    return response.get_json()['results'][0] if batch else response.get_json()


@pytest.fixture
def init_targets(context, monkeypatch):
    monkeypatch.setenv('BROWSER_UPLOAD_PREPARATION', 'true')
    monkeypatch.setattr(app, '_cleanup_failed_upload', lambda *_: None)
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blob', lambda *args, **kwargs: 'physical')
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blobs_batch', lambda *args: {'photo.jpg': 'physical', 'clip.mp4': 'physical'})
    monkeypatch.setattr(app, '_create_direct_upload_blob_url', lambda name: ('original-url', 'expiry'))
    monkeypatch.setattr(app, '_create_direct_thumbnail_upload_blob_url', lambda name: ('staging-' + name, 'expiry'))
    monkeypatch.setattr(app, '_create_final_derivative_upload_blob_url', lambda name: ('final-' + name, 'final-expiry'))


@pytest.mark.parametrize('batch', [False, True])
def test_direct_derivatives_are_off_by_default_and_change_nothing(init_targets, monkeypatch, batch):
    monkeypatch.delenv('IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED', raising=False)
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})
    assert value['derivativeId'] is None
    assert value['thumbnailBlobUrl'] == 'staging-physical' and value['previewBlobUrl'] == 'staging-preview/physical.jpg'
    assert value['thumbnailSasExpiresAt'] == 'expiry'


@pytest.mark.parametrize('batch', [False, True])
def test_direct_derivatives_issue_final_names_scoped_to_this_photo(init_targets, monkeypatch, batch):
    from processing_artifacts import direct_id, direct_name
    monkeypatch.setenv('IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED', 'true')
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})
    derivative_id = direct_id('library', 'physical')
    assert value['derivativeId'] == derivative_id
    assert value['thumbnailBlobUrl'] == 'final-' + direct_name('library', 'physical', 'thumbnail', derivative_id)
    assert value['previewBlobUrl'] == 'final-' + direct_name('library', 'physical', 'preview', derivative_id)
    assert value['thumbnailSasExpiresAt'] == 'final-expiry'


@pytest.mark.parametrize('batch', [False, True])
def test_direct_derivatives_without_preview_offer_only_the_thumbnail(init_targets, monkeypatch, batch):
    monkeypatch.setenv('IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED', 'true')
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True})
    assert value['derivativeId'] and value['previewBlobUrl'] is None and '/thumbnail/' in value['thumbnailBlobUrl']


@pytest.mark.parametrize('batch', [False, True])
def test_videos_keep_the_legacy_names(init_targets, monkeypatch, batch):
    monkeypatch.setenv('IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED', 'true')
    value = _init(batch, {'filename': 'clip.mp4', 'totalSize': 100, 'directToBlob': True})
    assert value['derivativeId'] is None and value['thumbnailBlobUrl'] == 'staging-physical'


@pytest.mark.parametrize('batch', [False, True])
def test_a_failed_final_sas_falls_back_to_the_legacy_names(init_targets, monkeypatch, batch):
    monkeypatch.setenv('IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED', 'true')
    monkeypatch.setattr(app, '_create_final_derivative_upload_blob_url', lambda name: (_ for _ in ()).throw(RuntimeError('no key')))
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})
    assert value['derivativeId'] is None and value['previewBlobUrl'] == 'staging-preview/physical.jpg'


def test_final_derivative_sas_is_create_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(app, '_create_blob_sas_url', lambda container, name, **kw: seen.update(container=container, name=name, **kw) or ('url', 'x'))
    app._create_final_derivative_upload_blob_url('derived/v1/a/b/thumbnail/c.jpg')
    permissions = str(seen['permissions'])
    assert 'c' in permissions and 'w' not in permissions and 'd' not in permissions and 'r' not in permissions
    assert seen['container'] == app.BLOB_THUMBNAIL_CONTAINER


def test_finalize_accepts_only_the_echo_of_this_photos_id():
    import storage_utils
    from processing_artifacts import direct_id
    row = {'PartitionKey': 'lib', 'RowKey': 'photo.jpg', 'anonymousImageId': 'physical'}
    mine = direct_id('lib', 'physical')
    assert storage_utils._client_derivative_id(row, {'derivativeId': mine}) == mine
    for echo in (direct_id('lib', 'other'), direct_id('other', 'physical'), '', None, 5, 'x' * 32):
        assert storage_utils._client_derivative_id(row, {'derivativeId': echo}) == ''
    assert storage_utils._client_derivative_id(row, None) == ''
    assert storage_utils._client_derivative_id({**row, 'anonymousImageId': ''}, {'derivativeId': mine}) == ''


def test_unfenced_finalize_verifies_the_final_name_not_the_legacy_one(monkeypatch):
    import storage_utils, benchmark_upload
    from processing_artifacts import direct_id, direct_name
    seen = []
    monkeypatch.setattr(benchmark_upload, 'verify_jpeg', lambda storage, name, **kw: seen.append((name, kw)) or 1)
    row = {'PartitionKey': 'lib', 'RowKey': 'photo.jpg', 'anonymousImageId': 'physical'}
    storage_utils._verify_direct_derivative(row, 'preview', direct_id('lib', 'physical'), 1_500_000, 2048)
    assert seen == [(direct_name('lib', 'physical', 'preview', direct_id('lib', 'physical')), dict(byte_cap=1_500_000, edge_cap=2048))]


@pytest.mark.parametrize('batch', [False, True])
def test_grid_tile_target_is_off_by_default(init_targets, monkeypatch, batch):
    monkeypatch.delenv('UPLOAD_BROWSER_GRID_TILE_ENABLED', raising=False)
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})
    assert value['gridBlobUrl'] is None


@pytest.mark.parametrize('batch', [False, True])
def test_grid_tile_target_is_a_create_only_url_at_the_final_grid_name(init_targets, monkeypatch, batch):
    import grid_images
    monkeypatch.setenv('UPLOAD_BROWSER_GRID_TILE_ENABLED', 'true')
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})
    assert value['gridBlobUrl'] == 'final-' + grid_images.blob_name('physical')   # the create-only helper, not the write one


@pytest.mark.parametrize('batch', [False, True])
def test_grid_tile_is_never_offered_without_a_preview_for_videos_or_when_grid_images_are_off(init_targets, monkeypatch, batch):
    monkeypatch.setenv('UPLOAD_BROWSER_GRID_TILE_ENABLED', 'true')
    assert _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True})['gridBlobUrl'] is None
    assert _init(batch, {'filename': 'clip.mp4', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})['gridBlobUrl'] is None
    monkeypatch.setenv('GRID_IMAGES_ENABLED', 'false')
    assert _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})['gridBlobUrl'] is None


@pytest.mark.parametrize('batch', [False, True])
def test_a_failed_grid_sas_offers_no_tile_and_leaves_the_rest_of_init_alone(init_targets, monkeypatch, batch):
    monkeypatch.setenv('UPLOAD_BROWSER_GRID_TILE_ENABLED', 'true')
    monkeypatch.setattr(app, '_create_final_derivative_upload_blob_url', lambda name: (_ for _ in ()).throw(RuntimeError('no key')))
    value = _init(batch, {'filename': 'photo.jpg', 'totalSize': 100, 'directToBlob': True, 'includePreview': True})
    assert value['gridBlobUrl'] is None and value['previewBlobUrl'] == 'staging-preview/physical.jpg'
