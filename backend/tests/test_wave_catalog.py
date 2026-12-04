import io
import json
from types import SimpleNamespace

import pytest
from azure.core.exceptions import ResourceExistsError,ResourceModifiedError,ResourceNotFoundError

import storage_utils as su
from execution_lease import ExecutionLeases,execution_scope
from upload_waves import ShadowWaves
from test_upload_waves import AtomicTable,close,finish_scan
from fakes import FakeTable
from wave_catalog import CatalogPublisher,BuildGuard
from wave_publication import ObligationLedger,compute_obligations


class Blobs:
    def __init__(self):self.rows={};self.counter=0;self.fail=None
    def get_blob_client(self,container,blob):
        service=self
        class Blob:
            container_name=container
            blob_name=blob
            def get_blob_properties(self):
                try:data,version,settings,metadata=service.rows[container,blob]
                except KeyError:raise ResourceNotFoundError('missing')
                return SimpleNamespace(size=len(data),etag=version,content_settings=settings,metadata=metadata)
            def upload_blob(self,data,overwrite=False,etag=None,**kw):
                key=(container,blob)
                if service.fail and service.fail in blob:raise OSError('upload unavailable')
                if etag and (key not in service.rows or service.rows[key][1]!=etag):raise ResourceModifiedError('changed')
                if key in service.rows and not overwrite and etag is None:raise ResourceExistsError('exists')
                service.counter+=1
                service.rows[key]=(data.read() if hasattr(data,'read') else data,str(service.counter),kw.get('content_settings'),kw.get('metadata',{}))
                return {'etag': str(service.counter)}
            def download_blob(self,**kw):
                props=self.get_blob_properties()
                if kw.get('etag') and kw['etag']!=props.etag:raise ResourceModifiedError('changed')
                data=service.rows[container,blob][0]
                return SimpleNamespace(readall=lambda:data,chunks=lambda:iter([data]),readinto=lambda handle:handle.write(data))
        return Blob()


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv('APP_ROLE','index-worker')
    monkeypatch.setattr(su,'_ROLE_MAY_BUILD_INDEXES',True)
    monkeypatch.setattr(su,'INDEX_DISK_CACHE_DIR','')
    persons,faces=FakeTable(),FakeTable()
    blobs=Blobs()
    for name,value in [('person_table_client',persons),('face_table_client',faces),
        ('blob_service_client',blobs),('blob_lexical_index_container','lexical-index')]:
        monkeypatch.setitem(su._CTX,name,value)
    persons.upsert_entity(dict(PartitionKey='u',RowKey='person',name='Alice',faceIds='["f"]'))
    faces.upsert_entity(dict(PartitionKey='u',RowKey='f',filename='photo.jpg',personId='person',bbox='{}'))
    store=ShadowWaves(AtomicTable(),'u'); opened=store.open_session('s',0);close(store,'s',opened)
    wave=finish_scan(store,opened['waveId'])
    store.commit_assignment(wave['waveId'],'frontier',manifest_digest=wave['manifestDigest'])
    leases=ExecutionLeases(store.table,partition=store.partition)
    ownership=leases.claim('u',wave['waveId'],'index','frontier')
    def check():leases.check(ownership)
    return store,wave,leases,ownership,blobs,check


def test_real_people_publisher_produces_verified_generation_and_replays_without_build(world,monkeypatch):
    store,wave,leases,owner,blobs,check=world
    publisher=CatalogPublisher(store,wave['waveId'],su,check)
    with execution_scope(leases,owner,store,check):
        generation=publisher.publish('people','a'*64)
        monkeypatch.setattr(su,'refresh_user_people_index',lambda *a,**k:pytest.fail('replayed builder'))
        assert publisher.publish('people','a'*64)==generation
    immutable=[key for key in blobs.rows if key[1].startswith('wave-projections/')]
    assert len(immutable)==2
    manifest=su._load_people_index_manifest('u')
    assert manifest['sourceVersion']=='a'*64


def test_swallowed_blob_failure_cannot_create_receipt(world):
    store,wave,leases,owner,blobs,check=world
    blobs.fail='people'
    with execution_scope(leases,owner,store,check):
        with pytest.raises((RuntimeError,OSError)):
            CatalogPublisher(store,wave['waveId'],su,check).publish('people','a'*64)
    assert not store._get(f"publication!{wave['waveId']}!"+'a'*64)


def test_missing_immutable_generation_is_not_accepted_on_replay(world):
    store,wave,leases,owner,blobs,check=world
    publisher=CatalogPublisher(store,wave['waveId'],su,check)
    with execution_scope(leases,owner,store,check):
        publisher.publish('people','a'*64)
        del blobs.rows[next(k for k in blobs.rows if k[1].startswith('wave-projections/'))]
        with pytest.raises(ResourceNotFoundError):publisher.publish('people','a'*64)


def test_alias_changed_after_build_started_is_not_overwritten():
    blobs=Blobs();client=blobs.get_blob_client('c','alias')
    client.upload_blob(b'old')
    guard=BuildGuard(blobs.get_blob_client,[('c','alias')],lambda:None)
    client.upload_blob(b'newer',overwrite=True)
    from index_publication import guarded_publication,fenced
    with pytest.raises(ResourceModifiedError):
        with guarded_publication(guard):fenced(client).upload_blob(b'stale',overwrite=True)
    assert client.download_blob().readall()==b'newer'


def test_assignment_receipt_changes_obligation_identity_and_coverage():
    a=compute_obligations('u','wave','frozen',['people'],assignment_revision='a'*64)
    b=compute_obligations('u','wave','frozen',['people'],assignment_revision='b'*64)
    assert a!=b


def test_new_alias_created_during_build_is_not_overwritten():
    blobs=Blobs();client=blobs.get_blob_client('c','alias')
    guard=BuildGuard(blobs.get_blob_client,[('c','alias')],lambda:None)
    client.upload_blob(b'concurrent')
    from index_publication import guarded_publication,fenced
    with pytest.raises(ResourceExistsError):
        with guarded_publication(guard):fenced(client).upload_blob(b'stale',overwrite=True)
    assert client.download_blob().readall()==b'concurrent'


def test_alias_replaced_after_upload_cannot_be_recorded_as_our_output():
    blobs=Blobs();client=blobs.get_blob_client('c','alias')
    guard=BuildGuard(blobs.get_blob_client,[('c','alias')],lambda:None)
    result=client.upload_blob(b'ours')
    client.upload_blob(b'other',overwrite=True)
    with pytest.raises(RuntimeError,match='changed after upload'):guard.after_upload(client,result)
    assert not guard.outputs


@pytest.mark.parametrize('scope',['sort','access','albums','vector','people_embedding','dedup'])
def test_real_remaining_publishers_commit_empty_library_generations(world,monkeypatch,scope):
    store,wave,leases,owner,blobs,check=world
    from test_wave_recovery import RuntimeTable
    monkeypatch.setattr(su.vision_utils,'get_text_embedding_version',lambda:'test')
    monkeypatch.setattr(su.vision_utils,'get_text_embedding_dimension',lambda:su.PHOTO_EMBEDDING_DIMENSION)
    for name in ('metadata_table_client','albums_table_client','embeddings_table_client','hash_index_table_client'):
        monkeypatch.setitem(su._CTX,name,RuntimeTable())
    monkeypatch.setitem(su._CTX,'blob_vector_index_container','vectors')
    monkeypatch.setitem(su._CTX,'blob_people_embedding_index_container','people-embeddings')
    with execution_scope(leases,owner,store,check):
        assert CatalogPublisher(store,wave['waveId'],su,check).publish(scope,'a'*64)


@pytest.mark.parametrize('scope', ['sort', 'access', 'people', 'albums', 'search', 'vector', 'people_embedding', 'dedup'])
def test_real_catalog_publishers_include_browser_owned_video_without_inference(world, monkeypatch, scope):
    import gzip
    import app
    from test_wave_recovery import RuntimeTable
    store, wave, leases, owner, blobs, check = world
    metadata, hashes = RuntimeTable(), RuntimeTable()
    metadata.create_entity(dict(PartitionKey='u', RowKey='clip.mov', anonymousImageId='video',
        mimeType='video/quicktime', videoBrowserOnly=True, processing_state='active',
        faceCount=0, face_status='skipped', preview_status='skipped',
        thumbnail_status='failed', exif_status='failed', fileHash='d'*64,
        uploadDate='2026-10-25T18:00:00+00:00'))
    hashes.create_entity(dict(PartitionKey='u', RowKey='d'*64, filename='clip.mov'))
    monkeypatch.setitem(su._CTX, 'metadata_table_client', metadata)
    monkeypatch.setitem(su._CTX, 'hash_index_table_client', hashes)
    for name in ('albums_table_client', 'embeddings_table_client'):
        monkeypatch.setitem(su._CTX, name, RuntimeTable())
    monkeypatch.setitem(su._CTX, 'blob_vector_index_container', 'vectors')
    monkeypatch.setitem(su._CTX, 'blob_people_embedding_index_container', 'people-embeddings')
    monkeypatch.setattr(su.vision_utils, 'get_text_embedding_version', lambda: 'test')
    monkeypatch.setattr(su.vision_utils, 'get_text_embedding_dimension', lambda: su.PHOTO_EMBEDDING_DIMENSION)
    monkeypatch.setattr(su, 'LEXICAL_BUILD_HOOK', app._streaming_lexical_build)
    monkeypatch.setattr(su, 'download_media_bytes', lambda *a, **k: pytest.fail('Index downloaded video original'))
    with execution_scope(leases, owner, store, check):
        assert CatalogPublisher(store, wave['waveId'], su, check).publish(scope, 'd'*64)
    proof = json.loads(store._get(f"publication!{wave['waveId']}!"+'d'*64)['payload'])
    assert proof['scope'] == scope and proof['outputs']
    contents = []
    for output in proof['outputs']:
        data = blobs.rows[output['container'], output['blob']][0]
        contents.append(gzip.decompress(data) if data.startswith(b'\x1f\x8b') else data)
    if scope in ('sort', 'access', 'search', 'dedup'):
        assert any(b'clip.mov' in content for content in contents)


def test_people_embedding_scan_failure_cannot_publish_an_empty_success(world,monkeypatch):
    store,wave,leases,owner,blobs,check=world
    def failed(*args,**kwargs):raise OSError('scan failed')
    monkeypatch.setattr(su._CTX['face_table_client'],'query_entities',failed)
    with execution_scope(leases,owner,store,check):
        with pytest.raises(RuntimeError,match='no artifact'):
            CatalogPublisher(store,wave['waveId'],su,check).publish('people_embedding','a'*64)
    assert not store._get(f"publication!{wave['waveId']}!"+'a'*64)


def test_immutable_copy_preserves_stored_gzip_bytes(world,monkeypatch):
    import gzip
    store,wave,leases,owner,blobs,check=world
    source=blobs.get_blob_client('lexical-index','compressed')
    payload=gzip.compress(b'{"photos":[]}')
    source.upload_blob(payload)
    original=blobs.get_blob_client
    def client(container,blob):
        result=original(container,blob)
        download=result.download_blob
        def read(**options):
            assert options.get('decompress') is False
            return download(**options)
        if blob=='compressed':result.download_blob=read
        return result
    monkeypatch.setattr(blobs,'get_blob_client',client)
    publisher=CatalogPublisher(store,wave['waveId'],su,check)
    with execution_scope(leases,owner,store,check):
        output=publisher._copy('lexical-index','compressed',source.get_blob_properties().etag,'a'*64)
    assert blobs.rows[output['container'],output['blob']][0]==payload


def test_real_streaming_search_publishes_database_listing_and_summaries(world,monkeypatch):
    import app
    from test_wave_recovery import RuntimeTable
    store,wave,leases,owner,blobs,check=world
    monkeypatch.setitem(su._CTX,'metadata_table_client',RuntimeTable())
    monkeypatch.setattr(su,'LEXICAL_BUILD_HOOK',app._streaming_lexical_build)
    with execution_scope(leases,owner,store,check):
        assert CatalogPublisher(store,wave['waveId'],su,check).publish('search','b'*64)
    proof=json.loads(store._get(f"publication!{wave['waveId']}!"+'b'*64)['payload'])
    assert len(proof['outputs'])==7


def test_dedup_delete_epoch_race_cannot_receive_a_wave_receipt(world,monkeypatch):
    from test_wave_recovery import RuntimeTable
    import upload_hash_snapshot
    store,wave,leases,owner,blobs,check=world
    hashes=RuntimeTable()
    hashes.create_entity(dict(PartitionKey='u',RowKey=upload_hash_snapshot.DELETE_EPOCH_ROW,epoch='old'))
    monkeypatch.setitem(su._CTX,'hash_index_table_client',hashes)
    submit=hashes.submit_transaction
    def commit(operations):
        if len(operations)==2:
            marker=hashes.get_entity('u',upload_hash_snapshot.DELETE_EPOCH_ROW)
            submit([('update',dict(marker,epoch='deleted'),dict(etag=marker.metadata['etag'],match_condition='IfNotModified'))])
        return submit(operations)
    monkeypatch.setattr(hashes,'submit_transaction',commit)
    with execution_scope(leases,owner,store,check):
        with pytest.raises(ResourceModifiedError):
            CatalogPublisher(store,wave['waveId'],su,check).publish('dedup','c'*64)
    assert not store._get(f"publication!{wave['waveId']}!"+'c'*64)


@pytest.mark.parametrize('scope', ['sort', 'access'])
@pytest.mark.parametrize('invalid', ['cross-photo', 'malformed'])
def test_real_catalog_publishes_all_photos_despite_invalid_derivative_hints(world, monkeypatch, scope, invalid):
    import gzip
    from test_wave_recovery import RuntimeTable
    from processing_artifacts import published_name
    store, wave, leases, owner, blobs, check = world
    metadata = RuntimeTable()
    receipt = dict(schemaVersion=1, kind='thumbnail', library='u', photoId='old-photo', revision='old',
        sha256='f'*64, size=100, width=40, height=40, etag='etag', attempt='old-attempt')
    receipt['blob'] = published_name('u', 'old-photo', 'old', 'thumbnail', 'f'*64)
    raw = json.dumps(receipt) if invalid == 'cross-photo' else '{bad'
    metadata.create_entity(dict(PartitionKey='u', RowKey='replacement.jpg', anonymousImageId='current-photo',
        processingRevision='current', thumbnailArtifact=raw, previewArtifact=raw, thumbnail_status='failed'))
    metadata.create_entity(dict(PartitionKey='u', RowKey='healthy.jpg', anonymousImageId='healthy'))
    monkeypatch.setitem(su._CTX, 'metadata_table_client', metadata)
    obligation = 'e'*64
    with execution_scope(leases, owner, store, check):
        assert CatalogPublisher(store, wave['waveId'], su, check).publish(scope, obligation)
    proof = json.loads(store._get(f"publication!{wave['waveId']}!{obligation}")['payload'])
    artifacts = [blobs.rows[o['container'], o['blob']][0] for o in proof['outputs']]
    data = json.loads(gzip.decompress(next(d for d in artifacts if d.startswith(b'\x1f\x8b'))))
    assert {r['RowKey'] for r in data['rows']} == {'replacement.jpg', 'healthy.jpg'}
    row = next(r for r in data['rows'] if r['RowKey'] == 'replacement.jpg')
    if scope == 'sort': assert row['thumb'] == 'current-photo'
    else:
        assert row['blobName'] == 'current-photo'
        assert 'thumbnailArtifact' not in row and 'previewArtifact' not in row


@pytest.mark.parametrize('scope', ['sort', 'access'])
@pytest.mark.parametrize('failure', ['scan', 'data', 'manifest'])
def test_required_streaming_publisher_preserves_original_error_and_never_records_success(world, monkeypatch, scope, failure):
    from test_wave_recovery import RuntimeTable
    store, wave, leases, owner, blobs, check = world
    metadata = RuntimeTable()
    monkeypatch.setitem(su._CTX, 'metadata_table_client', metadata)
    error = OSError('original ' + failure + ' failed')
    def fail(*args, **kwargs): raise error
    publisher = CatalogPublisher(store, wave['waveId'], su, check)
    if failure == 'scan': monkeypatch.setattr(metadata, 'query_entities', fail)
    else:
        target = publisher._aliases(scope)[0 if failure == 'data' else 1]
        original = blobs.get_blob_client
        def client(container, blob):
            result = original(container, blob)
            if (container, blob) == target: result.upload_blob = fail
            return result
        monkeypatch.setattr(blobs, 'get_blob_client', client)
    with execution_scope(leases, owner, store, check):
        with pytest.raises(OSError) as caught:
            publisher.publish(scope, 'e'*64)
    assert caught.value is error
    assert not store._get(f"publication!{wave['waveId']}!" + 'e'*64)
    assert not any(name.startswith('wave-projections/') for _, name in blobs.rows)


def test_required_publisher_without_output_identifies_its_scope(world, monkeypatch):
    store, wave, leases, owner, _, check = world
    monkeypatch.setattr(su, 'refresh_user_sort_index', lambda *a, **kw: None)
    with execution_scope(leases, owner, store, check):
        with pytest.raises(RuntimeError, match=r'no artifact \(scope=sort\)'):
            CatalogPublisher(store, wave['waveId'], su, check).publish('sort', 'e'*64)
    assert not store._get(f"publication!{wave['waveId']}!" + 'e'*64)


@pytest.fixture
def full_embedding_world(world, monkeypatch):
    from test_wave_recovery import RuntimeTable
    *_, blobs, _check = world
    for name in ('metadata_table_client', 'embeddings_table_client'):
        monkeypatch.setitem(su._CTX, name, RuntimeTable())
    for scope in ('vector', 'people_embedding', 'tag_embedding'):
        monkeypatch.setitem(su._CTX, f'blob_{scope}_index_container', scope)
    monkeypatch.setattr(su.vision_utils, 'get_text_embedding_version', lambda: 'test')
    monkeypatch.setattr(su.vision_utils, 'get_text_embedding_dimension', lambda: su.PHOTO_EMBEDDING_DIMENSION)
    monkeypatch.setattr(su.vision_utils, 'image_encoder_available', lambda: True)
    return blobs


def embedding_aliases(scope):
    container = getattr(su, f'_{scope}_index_container_name')()
    return [(container, getattr(su, f'_{scope}_index_{suffix}_blob_name')('u'))
            for suffix in ('npz', 'manifest')]


@pytest.mark.parametrize('scope', ['vector', 'people_embedding', 'tag_embedding'])
@pytest.mark.parametrize('existing', [False, True])
def test_full_embedding_build_uses_only_declared_aliases_and_guard_etags(full_embedding_world, monkeypatch, scope, existing):
    from index_publication import guarded_publication
    blobs = full_embedding_world
    aliases = embedding_aliases(scope)
    raw = blobs.get_blob_client
    if existing:
        for pair in aliases:
            raw(*pair).upload_blob(b'{}')
    reads, uploads = [], []
    def client(container, blob):
        result = raw(container, blob)
        properties, upload = result.get_blob_properties, result.upload_blob
        def props():
            reads.append((container, blob))
            return properties()
        def publish(data, **options):
            uploads.append(((container, blob), dict(options)))
            return upload(data, **options)
        result.get_blob_properties, result.upload_blob = props, publish
        return result
    monkeypatch.setattr(blobs, 'get_blob_client', client)
    guard = BuildGuard(client, aliases, lambda: None)
    captured = dict(guard.aliases)
    with guarded_publication(guard):
        result = getattr(su, f'refresh_user_{scope}_index')('u', source_version='full')
        assert result is not None
    assert set(guard.outputs) == set(aliases)
    assert set(blobs.rows) == set(aliases)  # No unchecked random output.
    assert [pair for pair, _ in uploads] == aliases
    for pair, options in uploads:
        assert reads.count(pair) == 2  # Guard capture + post-upload verification only.
        if existing:
            from azure.core import MatchConditions
            assert options['etag'] == captured[pair]
            assert options['match_condition'] == MatchConditions.IfNotModified
        else:
            assert options['overwrite'] is False and 'etag' not in options
    manifest = json.loads(blobs.rows[aliases[1]][0])
    assert manifest['sourceVersion'] == 'full'
    assert manifest['blobName' if scope == 'vector' else 'npzBlobName'] == aliases[0][1]
    assert getattr(su, f'_load_{scope}_index_npz')('u').source_version == 'full'


@pytest.mark.parametrize('scope', ['vector', 'people_embedding', 'tag_embedding'])
@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('target', [0, 1], ids=['data', 'manifest'])
def test_full_embedding_build_cannot_overwrite_concurrent_declared_alias(full_embedding_world, monkeypatch, scope, existing, target):
    from index_publication import guarded_publication
    blobs = full_embedding_world
    aliases = embedding_aliases(scope)
    if existing:
        for pair in aliases:
            blobs.get_blob_client(*pair).upload_blob(b'{}')
    guard = BuildGuard(blobs.get_blob_client, aliases, lambda: None)
    name = '_build_user_vector_index_file' if scope == 'vector' else f'_build_user_{scope}_index_snapshot'
    build = getattr(su, name)
    def race(*args, **kwargs):
        result = build(*args, **kwargs)
        blobs.get_blob_client(*aliases[target]).upload_blob(b'concurrent', overwrite=True)
        return result
    monkeypatch.setattr(su, name, race)
    with pytest.raises(ResourceModifiedError if existing else ResourceExistsError):
        with guarded_publication(guard):
            getattr(su, f'refresh_user_{scope}_index')('u', source_version='stale')
    assert blobs.rows[aliases[target]][0] == b'concurrent'
    assert aliases[1] not in guard.outputs


@pytest.mark.parametrize('scope', ['vector', 'people_embedding', 'tag_embedding'])
@pytest.mark.parametrize('target', [0, 1], ids=['data', 'manifest'])
def test_full_embedding_build_preserves_original_guarded_upload_error(full_embedding_world, monkeypatch, scope, target):
    from index_publication import guarded_publication
    blobs = full_embedding_world
    aliases = embedding_aliases(scope)
    original = blobs.get_blob_client
    error = OSError('original embedding upload failure')
    def fail(*args, **kwargs):
        raise error
    def client(container, blob):
        result = original(container, blob)
        if (container, blob) == aliases[target]:
            result.upload_blob = fail
        return result
    monkeypatch.setattr(blobs, 'get_blob_client', client)
    guard = BuildGuard(client, aliases, lambda: None)
    with pytest.raises(OSError) as caught:
        with guarded_publication(guard):
            getattr(su, f'refresh_user_{scope}_index')('u', source_version='failed')
    assert caught.value is error
    assert aliases[1] not in guard.outputs


def test_incremental_search_publishes_one_delta_and_matches_a_full_build(world,monkeypatch):
    import app,search_db
    from test_wave_recovery import RuntimeTable
    store,wave,leases,owner,blobs,check=world
    metadata,dirty=RuntimeTable(),FakeTable()
    monkeypatch.setitem(su._CTX,'metadata_table_client',metadata)
    monkeypatch.setitem(su._CTX,'search_index_dirty_table_client',dirty)
    monkeypatch.setattr(su,'LEXICAL_BUILD_HOOK',app._streaming_lexical_build)
    monkeypatch.setattr(su,'SEARCH_SUMMARY_REFRESH_HOOK',app._refresh_library_summaries)
    def photo(name,**extra):
        return dict(PartitionKey='u',RowKey=name,uploadDate='2026-12-01T10:00:00+00:00',processing_state='complete',
                    anonymousImageId=name*3,**extra)
    for name in ('a.jpg','b.jpg'):metadata.create_entity(photo(name,tags='["sky"]'))
    publisher=CatalogPublisher(store,wave['waveId'],su,check)
    with execution_scope(leases,owner,store,check):
        assert publisher.publish('search','b'*64)  # first publish: no base yet, so the full build
        full_outputs=len(json.loads(store._get(f"publication!{wave['waveId']}!"+'b'*64)['payload'])['outputs'])
        monkeypatch.setattr(su,'WAVE_INCREMENTAL_PUBLISH',True)
        metadata.create_entity(photo('c.jpg',tags='["tree"]'))
        su.mark_wave_members_dirty('u',['c.jpg'])
        plan=su.wave_search_delta_plan('u')
        assert plan and plan['names']==1
        assert publisher.publish('search','c'*64)
    proof=json.loads(store._get(f"publication!{wave['waveId']}!"+'c'*64)['payload'])
    names={output['blob'] for output in proof['outputs']}
    assert len(proof['outputs'])<full_outputs  # no base database, listing or lexical manifest rewrite
    manifest=search_db.load_manifest('u')
    assert manifest['deltaSeq']==1
    assert search_db.open_database('u').all_filenames()=={'a.jpg','b.jpg','c.jpg'}
    assert not su._get_dirty_search_index_filenames('u','lexical')  # acknowledged by the delta
    # Nothing dirty -> no plan -> the full build is used.
    assert su.wave_search_delta_plan('u') is None
