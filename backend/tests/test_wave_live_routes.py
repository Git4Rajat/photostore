"""Real Flask guards: live admission must fail closed and remain tenant scoped."""
from types import SimpleNamespace
import pytest
import app
import wave_policy
from upload_waves import ShadowWaves, Conflict
from test_wave_recovery import RuntimeTable


@pytest.fixture
def live_api(monkeypatch):
    table=RuntimeTable();metadata=RuntimeTable();library=['u']
    for name in ('UPLOAD_WAVE_SOURCE_COMPLETION_ENABLED','PROCESSING_GENERATION_ENFORCEMENT_ENABLED'):
        monkeypatch.setenv(name,'true')
    monkeypatch.setenv('UPLOAD_WAVE_EXECUTION_ENABLED','true')
    builds={role:'qualified-build' for role in wave_policy.ROLES}
    certificate=wave_policy.certify(table,builds)
    monkeypatch.setenv('UPLOAD_WAVE_CAPABILITY_ID',certificate)
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID','qualified-build')
    store=ShadowWaves(table,'u')
    table.create_entity(store._row('policy',protocol=wave_policy.PROTOCOL,capabilityId=certificate,cleanupState=''))
    import wave_runtime
    monkeypatch.setattr(wave_runtime,'send_stage',lambda *args:None)
    monkeypatch.setattr(app,'jobs_table_client',table)
    from upload_session_fakes import RegistryTable
    monkeypatch.setattr(app,'upload_sessions_table_client',RegistryTable())
    # Terminal upload events also deliver pending maintenance handoffs. Keep
    # the real handoff path enabled with its queue dependency configured.
    monkeypatch.setattr(app,'index_maintenance_queue_client',
        SimpleNamespace(send_message=lambda *args,**kwargs:None))
    monkeypatch.setattr(app,'metadata_table_client',metadata)
    monkeypatch.setattr(app,'_require_library_context',lambda **kw:('owner',library[0],None))
    monkeypatch.setattr(app,'library_store',SimpleNamespace(is_owner=lambda account,lib:account=='owner' and lib=='u'))
    return app.app.test_client(),store,metadata,library


def test_live_route_enforces_capability_and_tenant(live_api,monkeypatch):
    client,store,metadata,library=live_api
    root='/upload/waves/live/sessions'
    assert client.post(root,json=dict(sessionId='s',declaredCount=1)).status_code==200
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID','unqualified')
    assert client.post(root,json=dict(sessionId='bad',declaredCount=0)).status_code==409
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID','qualified-build')
    library[0]='other'
    assert client.get('/upload/waves/live/'+store._required('session!s')['waveId']).status_code==409


@pytest.mark.parametrize('path',['/upload/init','/upload/init-batch','/upload/finalize','/upload/finalize-batch'])
def test_old_upload_client_cannot_bypass_live_parent(live_api,path):
    client,store,metadata,library=live_api
    response=client.post(path,json=dict(filename='a.jpg',sha256='a'*64))
    assert response.status_code==409
    assert response.json['code']=='wave_admission_required'
    assert not metadata.rows


def test_live_guard_resets_request_context_and_rejects_browser_processing(live_api):
    client,store,metadata,library=live_api
    assert client.post('/upload/client-processing',json={}).status_code==409
    assert not wave_policy.source_change_active()
    assert wave_policy.finalization_check() is False


def test_owner_abandon_is_explicit_and_closes_cancelled_wave_without_worker(live_api):
    client,store,metadata,library=live_api
    root='/upload/waves/live/sessions'
    opened=client.post(root,json=dict(sessionId='s',declaredCount=3)).json
    manifest=store._required('session!s')['manifestRevision']
    result=client.post(root+'/s/abandon',json=dict(manifestRevision=manifest,reason='Desktop lost'))
    assert result.status_code==200
    assert store.status(opened['waveId'])['completionOutcome']=='no_work'


def test_lifecycle_events_claim_the_opportunistic_recovery_nudge_at_most_once_per_window(live_api,monkeypatch):
    """_drive() piggybacks an opportunistic recover_library() sweep on every
    real wave-lifecycle event (close/resolve-to-completion/repair/abandon)
    instead of a standalone polling job. The claim must be durable (a Table
    Storage row other replicas/processes also see), not an in-process dict,
    and bounded to one sweep per library per window even across several
    separate lifecycle events in quick succession."""
    client,store,metadata,library=live_api
    root='/upload/waves/live/sessions'
    calls=[]
    import wave_recovery
    monkeypatch.setattr(wave_recovery,'recover_library',
        lambda *a,**k:(calls.append((a,k)) or (0,0,'')))
    for session in ('s1','s2'):
        opened=client.post(root,json=dict(sessionId=session,declaredCount=3)).json
        manifest=store._required('session!'+session)['manifestRevision']
        result=client.post(root+'/'+session+'/abandon',
            json=dict(manifestRevision=manifest,reason='Desktop lost'))
        assert result.status_code==200
    assert len(calls)==1
    assert calls[0][0][1]=='u'  # library id passed through unchanged
    claim=store._get('recovery-nudge')
    assert claim is not None and claim['nextEligibleAt']>store.clock()


def test_recovery_sweep_resumes_from_a_durable_cursor_and_reaches_every_wave(live_api,monkeypatch):
    """A sweep used to restart at the first wave page every time, so a stuck wave beyond it (22 waves,
    stuck ones at 14 and 18 in production) was never revisited. The cursor must persist on the claim row,
    survive the next claim, and wrap to the start once the whole library has been covered."""
    from routes.upload_wave_shadow import _maybe_recover_stuck_stages,_RECOVERY_SWEEP_INTERVAL_SECONDS
    client,store,metadata,library=live_api
    import wave_recovery
    seen=[];cursors=iter(['wave!page-one','wave!page-two',''])
    monkeypatch.setattr(wave_recovery,'recover_library',
        lambda *a,**k:(seen.append(k['after']) or (0,0,next(cursors))))
    now=[1000.0]
    swept=ShadowWaves(store.table,'u',clock=lambda:now[0])
    for _ in range(3):
        _maybe_recover_stuck_stages(swept)
        now[0]+=_RECOVERY_SWEEP_INTERVAL_SECONDS+1
    assert seen==['','wave!page-one','wave!page-two']
    assert swept._get('recovery-nudge')['after']==''


def test_recovery_sweep_visits_waves_beyond_the_first_page(live_api,monkeypatch):
    """End to end over real wave rows: with 22 waves and one page per sweep, the wave past position 20
    must still be advanced by a later sweep."""
    from routes.upload_wave_shadow import _maybe_recover_stuck_stages,_RECOVERY_SWEEP_INTERVAL_SECONDS
    import routes.upload_wave_shadow as shadow
    client,store,metadata,library=live_api
    monkeypatch.setattr(shadow,'_RECOVERY_SWEEP_WAVE_PAGES',1)
    visited=[]
    import wave_recovery
    real=wave_recovery.advance_wave
    monkeypatch.setattr(wave_recovery,'advance_wave',
        lambda work,s,library,wave_id:(visited.append(wave_id) or real(work,s,library,wave_id)))
    now=[1000.0]
    swept=ShadowWaves(store.table,'u',clock=lambda:now[0])
    ids=[]
    for index in range(22):
        opened=swept.open_session('s%02d'%index,0)
        ids.append(opened['waveId'])
        swept.close('s%02d'%index,opened['manifestRevision'],'auto-complete')
    for _ in range(2):
        _maybe_recover_stuck_stages(swept)
        now[0]+=_RECOVERY_SWEEP_INTERVAL_SECONDS+1
    assert set(ids)<=set(visited)


def test_opportunistic_nudge_claim_is_durable_not_per_process(live_api):
    """A second ShadowWaves instance over the same table (standing in for a
    different replica/worker process) must see and respect the same claim --
    an in-process-only cooldown would not."""
    from routes.upload_wave_shadow import _claim_recovery_nudge
    client,store,metadata,library=live_api
    assert _claim_recovery_nudge(store) is True
    other_process_view=ShadowWaves(store.table,store.library)
    assert _claim_recovery_nudge(other_process_view) is False


def test_resolve_autocloses_and_replay_is_idempotent(live_api):
    client,store,metadata,library=live_api
    root='/upload/waves/live/sessions'
    opened=client.post(root,json=dict(sessionId='s',declaredCount=1)).json
    client.post(root+'/s/items',json=dict(items=[dict(itemId='i',filename='a.jpg')]))
    metadata.create_entity(dict(PartitionKey='u',RowKey='a.jpg',anonymousImageId='p',processingRevision='r'))
    body=dict(itemId='i',outcome='accepted',filename='a.jpg')
    first=client.post(root+'/s/resolve',json=body)
    assert first.status_code==200 and first.json['state']=='closed'
    second=client.post(root+'/s/resolve',json=body)
    assert second.status_code==200
    assert store.status(opened['waveId'])['memberCount']==1


def test_stopped_selection_keeps_accepted_member_and_dispatches_vision(live_api,monkeypatch):
    client,store,metadata,library=live_api
    import wave_runtime
    sent=[]
    monkeypatch.setattr(wave_runtime,'send_stage',lambda *args:sent.append(args))
    root='/upload/waves/live/sessions'
    opened=client.post(root,json=dict(sessionId='stopped',declaredCount=3)).json
    assert client.post(root+'/stopped/items',json=dict(items=[
        dict(itemId=str(i),filename=f'{i}.jpg') for i in range(3)])).status_code==200
    metadata.create_entity(dict(PartitionKey='u',RowKey='0.jpg',anonymousImageId='p',processingRevision='r'))
    accepted=client.post(root+'/stopped/resolve',json=dict(itemId='0',outcome='accepted',filename='0.jpg'))
    assert accepted.status_code==200 and accepted.json['state']=='open'
    for item in ('1','2'):
        response=client.post(root+'/stopped/resolve',json=dict(itemId=item,outcome='cancelled'))
        assert response.status_code==200
    assert response.json['state']=='closed'
    wave=store.status(opened['waveId'])
    assert wave['state']=='processing_pending' and wave['memberCount']==1
    assert metadata.get_entity('u','0.jpg')['anonymousImageId']=='p'
    assert any(message[1].startswith('wave-vision:') for message in sent)


def test_protocol_discovery_is_authenticated_library_scoped(live_api):
    client,store,metadata,library=live_api
    live=client.get('/upload/waves/protocol')
    assert live.json=={'protocol':'live'} and live.headers['Cache-Control']=='no-store'
    library[0]='old'
    assert client.get('/upload/waves/protocol').json=={'protocol':'legacy'}


def test_finalize_contention_returns_retryable_response_not_tuple_500(live_api, monkeypatch):
    from flask import Blueprint, Flask, jsonify
    from routes.upload_wave_live import install
    from upload_waves import Conflict
    import upload_wave_shadow
    _, store, metadata, _ = live_api
    store.open_session('batch', 1)
    store.register('batch', [dict(itemId='i', filename='a.jpg')])
    bp = Blueprint('contention_upload', __name__)
    install(bp)

    @bp.route('/upload/finalize-batch', methods=['POST'])
    def finalize():
        return jsonify(results=[dict(complete=True, filename='a.jpg', duplicates=[])])

    api = Flask('contention_test')
    api.register_blueprint(bp)
    def conflict(*args, **kwargs):
        raise Conflict('Concurrent wave mutation; retry the request')
    monkeypatch.setattr(upload_wave_shadow, 'resolve_sources', conflict)
    response = api.test_client().post('/upload/finalize-batch', json=dict(files=[dict(
        filename='a.jpg', sha256='a'*64, waveSessionId='batch', waveItemId='i')]))
    assert response.status_code == 503
    assert response.json['code'] == 'wave_admission_retry'
    assert not wave_policy.source_change_active()
    assert wave_policy.finalization_check() is False


def test_successful_replay_keeps_committed_outcome_and_source_fence(live_api):
    from upload_waves import Conflict
    from upload_wave_shadow import resolve_source
    _, store, metadata, _ = live_api
    store.open_session('batch', 2)
    store.register('batch', [dict(itemId='a',filename='a.jpg'),dict(itemId='b',filename='b.jpg')])
    for item in ('a','b'):
        metadata.create_entity(dict(PartitionKey='u',RowKey=item+'.jpg',anonymousImageId=item,
                                    processingRevision='r-'+item))
    # First batch committed A, then lost the response before B was admitted.
    first = resolve_source(store,metadata,'batch','a','accepted','a.jpg')
    # Re-running dedup on a finalize retry can now report A as a duplicate.
    replay = resolve_source(store,metadata,'batch','a','duplicate','a.jpg')
    assert replay['resolvedCount'] == first['resolvedCount'] == 1
    assert store._required(store.item_key('batch','a'))['outcome'] == 'accepted'
    resolve_source(store,metadata,'batch','b','accepted','b.jpg')
    assert store._required('session!batch')['resolvedCount'] == 2
    assert store.status(first['waveId'])['memberCount'] == 2
    metadata.rows['u','a.jpg']['processingRevision'] = 'changed'
    with pytest.raises(Conflict, match='cannot be rebound'):
        resolve_source(store,metadata,'batch','a','duplicate','a.jpg')


def test_partial_finalize_batch_replays_and_keeps_unadmitted_sources_publishable(live_api, monkeypatch):
    from flask import Blueprint, Flask, jsonify
    from routes.upload_wave_live import install
    from upload_waves import Conflict
    import upload_wave_shadow
    _, store, metadata, _ = live_api
    store.open_session('partial', 2)
    store.register('partial',[dict(itemId=k,filename=k+'.jpg') for k in 'ab'])
    for k in 'ab':
        metadata.create_entity(dict(PartitionKey='u',RowKey=k+'.jpg',anonymousImageId=k,processingRevision='r-'+k,fileHash=k*64))
    bp=Blueprint('partial_upload',__name__);install(bp)
    @bp.route('/upload/finalize-batch',methods=['POST'])
    def finalized():
        # Sources already persisted; their hash index can report themselves.
        return jsonify(results=[dict(complete=True,filename=k+'.jpg',duplicates=[dict(filename=k+'.jpg')]) for k in 'ab'])
    api=Flask('partial_test');api.register_blueprint(bp)
    original=upload_wave_shadow.resolve_sources;fail=[True]
    def resolve(store,table,session,sources):
        if fail[0]:
            fail[0]=False
            raise Conflict('Concurrent wave mutation; retry the request')
        return original(store,table,session,sources)
    monkeypatch.setattr(upload_wave_shadow,'resolve_sources',resolve)
    body=dict(files=[dict(filename=k+'.jpg',sha256=k*64,waveSessionId='partial',waveItemId=k) for k in 'ab'])
    client=api.test_client()
    assert client.post('/upload/finalize-batch',json=body).status_code==503
    # The bounded page is atomic: a failed shared-control mutation admits
    # neither source, so the retry does not inherit a half-resolved batch.
    assert store._required('session!partial')['resolvedCount']==0
    response=client.post('/upload/finalize-batch',json=body)
    assert response.status_code==200
    receipts=[entry['waveResolution'] for entry in response.json['results']]
    assert [(receipt['sessionId'],receipt['itemId']) for receipt in receipts]==[('partial','a'),('partial','b')]
    assert receipts[-1]['state']=='closed'
    parent=store._required('session!partial')
    assert parent['resolvedCount']==2 and parent['state']=='closed'
    assert all(store._required(store.item_key('partial',k))['outcome']=='duplicate' for k in 'ab')
    assert all(not member['needsProjection'] for member in store._page('e!'+parent['waveId']+'!m!'))


def test_finalize_closing_the_intake_defers_the_recovery_sweep_until_the_reply_is_sent(live_api, monkeypatch):
    from flask import Blueprint, Flask, jsonify
    from routes.upload_wave_live import install
    import wave_recovery
    _, store, metadata, _ = live_api
    store.open_session('last', 1)
    store.register('last', [dict(itemId='a', filename='a.jpg')])
    metadata.create_entity(dict(PartitionKey='u', RowKey='a.jpg', anonymousImageId='a', processingRevision='r-a'))
    bp = Blueprint('deferred_sweep', __name__); install(bp)
    @bp.route('/upload/finalize-batch', methods=['POST'])
    def finalized():
        return jsonify(results=[dict(complete=True, filename='a.jpg', duplicates=[])])
    api = Flask('deferred_sweep_test'); api.register_blueprint(bp)
    sweeps = []
    monkeypatch.setattr(wave_recovery, 'recover_library', lambda *a, **k: (sweeps.append(a[1]) or (0, 0, '')))
    response = api.test_client().post('/upload/finalize-batch', json=dict(files=[dict(
        filename='a.jpg', sha256='a'*64, waveSessionId='last', waveItemId='a')]))
    assert response.status_code == 200 and response.json['results'][0]['waveResolution']['state'] == 'closed'
    assert sweeps == []
    assert store._get('recovery-nudge') is None
    response.close()
    assert sweeps == ['u']
    assert store._get('recovery-nudge') is not None


def test_a_failing_deferred_recovery_sweep_is_contained(live_api, monkeypatch):
    from routes.upload_wave_shadow import _recover_after_response
    _, store, _, _ = live_api
    import wave_recovery
    def broken(*args, **kwargs):
        raise RuntimeError('sweep failed')
    monkeypatch.setattr(wave_recovery, 'recover_library', broken)
    _recover_after_response(store)


@pytest.mark.parametrize('path',['/upload/waves/protocol','/upload/init','/upload/finalize-batch'])
def test_fresh_preparation_blocks_intake_instead_of_legacy_fallback(live_api,monkeypatch,path):
    client,store,metadata,library=live_api
    monkeypatch.setenv('UPLOAD_WAVE_BOOTSTRAP_PENDING','true')
    response=client.get(path) if path.endswith('/protocol') else client.post(path,json={})
    assert response.status_code==503
    assert not metadata.rows


def test_batched_duplicate_and_failed_outcomes_close_once_and_replay(live_api):
    client, store, metadata, library = live_api
    root = '/upload/waves/live/sessions'
    client.post(root, json=dict(sessionId='batch', declaredCount=3))
    client.post(root + '/batch/items', json=dict(items=[dict(itemId=k, filename=k+'.jpg') for k in 'abc']))
    metadata.create_entity(dict(PartitionKey='u', RowKey='a.jpg', anonymousImageId='p', processingRevision='r'))
    body = dict(items=[dict(itemId='a', outcome='duplicate', filename='a.jpg'),
                       dict(itemId='b', outcome='failed'), dict(itemId='c', outcome='cancelled')])
    first = client.post(root + '/batch/resolve-batch', json=body)
    assert first.status_code == 200 and first.json['state'] == 'closed'
    assert first.json['resolvedCount'] == 3
    replay = client.post(root + '/batch/resolve-batch', json=body)
    assert replay.status_code == 200 and replay.json['manifestRevision'] == first.json['manifestRevision']
    assert store.status(first.json['waveId'])['memberCount'] == 1
    library[0] = 'other'
    assert client.post(root + '/batch/resolve-batch', json=body).status_code == 409


def test_batch_resolution_partial_failure_is_retryable(live_api, monkeypatch):
    import upload_wave_shadow
    from azure.core.exceptions import AzureError
    client, store, _, _ = live_api
    root = '/upload/waves/live/sessions'
    client.post(root, json=dict(sessionId='retry', declaredCount=2))
    client.post(root + '/retry/items', json=dict(items=[dict(itemId=k, filename=k+'.jpg') for k in 'ab']))
    original = upload_wave_shadow.resolve_sources
    failed = [False]
    def resolve(store, table, session, sources, **kwargs):
        if sources[0][0] == 'b' and not failed[0]:
            failed[0] = True
            raise AzureError('lost storage response')
        return original(store, table, session, sources, **kwargs)
    monkeypatch.setattr(upload_wave_shadow, 'resolve_sources', resolve)
    body = dict(items=[dict(itemId=k, outcome='failed') for k in 'ab'])
    assert client.post(root + '/retry/resolve-batch', json=body).status_code == 503
    assert store._required('session!retry')['resolvedCount'] == 1
    response = client.post(root + '/retry/resolve-batch', json=body)
    assert response.status_code == 200 and response.json['state'] == 'closed'
    assert response.json['resolvedCount'] == 2


def test_registration_contention_is_a_distinct_retryable_conflict(live_api,monkeypatch):
    from upload_waves import MutationContention,ShadowWaves
    client,store,metadata,library=live_api
    root='/upload/waves/live/sessions'
    client.post(root,json=dict(sessionId='s',declaredCount=1))
    def busy(*args,**kwargs):raise MutationContention('Concurrent wave mutation; retry the request')
    monkeypatch.setattr(ShadowWaves,'register',busy)
    response=client.post(root+'/s/items',json={'items':[{'itemId':'i','filename':'a.jpg'}]})
    assert response.status_code==409
    assert response.json['code']=='wave_mutation_contention'
    assert response.headers['Retry-After']=='1'


def test_open_never_admits_without_a_durable_session_directory(live_api,monkeypatch):
    from azure.core.exceptions import AzureError
    client,store,_,_=live_api
    def unavailable(*args):raise AzureError('queue unavailable')
    monkeypatch.setattr(app.upload_sessions_table_client,'submit_transaction',unavailable)
    result=client.post('/upload/waves/live/sessions',json=dict(sessionId='no-wake',declaredCount=10))
    assert result.status_code==503
    assert store._get(store.session_key('no-wake')) is None


def test_existing_heartbeat_renews_authenticated_parent_but_cannot_resurrect_it(live_api,monkeypatch):
    client,store,_,library=live_api
    monkeypatch.setattr(app,'_require_user_id',lambda **kw:('owner',None))
    monkeypatch.setattr(app,'_mark_upload_activity_heartbeat',lambda user:None)
    client.post('/upload/waves/live/sessions',json=dict(sessionId='lease',declaredCount=2))
    result=client.post('/upload/transfer-heartbeat',json=dict(waveSessionId='lease',libraryId='forged'))
    assert result.status_code==200 and result.json['leaseActive']
    parent=store._required(store.session_key('lease'))
    assert parent['leaseExpiresAt']-parent['heartbeatAt']==pytest.approx(300)
    store.table.submit_transaction([store._change(parent,dict(parent,leaseExpiresAt=1))])
    result=client.post('/upload/transfer-heartbeat',json=dict(waveSessionId='lease'))
    assert result.status_code==200 and result.json['leaseActive'] is False
    assert store._required(store.session_key('lease'))['leaseExpiresAt']==1
    library[0]='other'
    # A different library cannot renew this parent's lease.
    result=client.post('/upload/transfer-heartbeat',json=dict(waveSessionId='lease'))
    assert not result.json.get('leaseActive')
    assert store._required(store.session_key('lease'))['leaseExpiresAt']==1


def test_discard_absent_session_needs_no_admission_queue_or_resume_ancestor(live_api,monkeypatch):
    client,store,_,_=live_api
    result=client.post('/upload/waves/live/sessions/never-admitted/abandon',json=dict(reason='User discarded'))
    assert result.status_code==200 and result.json['state']=='absent'
    assert store._required(store.session_key('never-admitted'))['discardAbsent']
    assert store._get('control') is None


def test_discard_uses_current_revision_without_reopening_intake(live_api,monkeypatch):
    client,store,_,_=live_api
    parent=store.open_session('discard',2)
    store.register('discard',[dict(itemId='one',filename='one.jpg')])
    store.resolve('discard','one',outcome='accepted',filename='one.jpg',photo_id='photo',processing_revision='revision',required_steps=['face'])
    result=client.post('/upload/waves/live/sessions/discard/abandon',json=dict(reason='User discarded'))
    assert result.status_code==200 and result.json['state']=='abandoned'
    assert store._required(store.item_key('discard','one'))['outcome']=='accepted'
    assert store._required(store.wave_key(parent['waveId']))['memberCount']==1
    assert client.post('/upload/waves/live/sessions/discard/abandon',json=dict(reason='Retry discard')).status_code==200


def test_open_does_not_require_an_expiry_queue(live_api,monkeypatch):
    client,store,_,_=live_api
    monkeypatch.setattr(app,'queue_service_client',None)
    result=client.post('/upload/waves/live/sessions',json=dict(sessionId='without-queue',declaredCount=1))
    assert result.status_code==200
    assert store._get(store.session_key('without-queue'))['state']=='open'


def test_missing_source_still_reports_missing_photo_only_during_resolution(live_api):
    client,store,_,_=live_api
    store.open_session('missing-source',1)
    store.register('missing-source',[dict(itemId='one',filename='one.jpg')])
    result=client.post('/upload/waves/live/sessions/missing-source/resolve',json=dict(
        itemId='one',outcome='accepted',filename='one.jpg'))
    assert result.status_code==409 and result.json['error']=='Finalized photo not found'


def test_unleased_heartbeat_upgrades_without_queue(live_api,monkeypatch):
    client,store,_,_=live_api
    store.open_session('old-unleased',1)
    monkeypatch.setattr(app,'_require_user_id',lambda **kw:('owner',None))
    monkeypatch.setattr(app,'_mark_upload_activity_heartbeat',lambda user:None)
    monkeypatch.setattr(app,'queue_service_client',None)
    result=client.post('/upload/transfer-heartbeat',json=dict(waveSessionId='old-unleased'))
    assert result.status_code==200 and result.json['leaseActive']
    assert store._required(store.session_key('old-unleased'))['leaseExpiresAt']>store.clock()


def test_discard_tombstone_prevents_late_open_and_core_handoff(live_api):
    client,store,_,_=live_api
    result=client.post('/upload/waves/live/sessions/late-open/discard',json=dict(reason='Discard'))
    assert result.status_code==200 and result.json['state']=='absent'
    late=store.open_session('late-open',100)
    assert late['state']=='abandoned' and late['discardAbsent']
    with pytest.raises(Conflict,match='closed'):
        store.register('late-open',[dict(itemId='one',filename='one.jpg')])
    assert store._get('control') is None
    from upload_session_registry import Sessions
    directory=Sessions(app.upload_sessions_table_client,store.library,clock=store.clock)
    directory.track('late-open')
    assert not directory.reconcile(store,lambda *args:pytest.fail('No wave to drive'))
    assert directory.get('session!late-open') is None


def test_open_committing_first_is_fenced_and_closed_by_discard_retry(live_api):
    client,store,_,_=live_api
    store.table.before_commit=lambda:store.open_session('racing',1)
    result=client.post('/upload/waves/live/sessions/racing/discard',json=dict(reason='Discard'))
    assert result.status_code==200 and result.json['state']=='abandoned'
    parent=store._required(store.session_key('racing'))
    assert parent['state']=='abandoned' and parent.get('abandoning')
    assert store._required(store.wave_key(parent['waveId']))['openSessions']==0


def test_discard_committing_first_prevents_inflight_open_transaction(live_api):
    client,store,_,_=live_api
    def discard_first():
        result=client.post('/upload/waves/live/sessions/racing/discard',json=dict(reason='Discard'))
        assert result.status_code==200 and result.json['state']=='absent'
    store.table.before_commit=discard_first
    result=store.open_session('racing',1)
    assert result.get('discardAbsent') and result['state']=='abandoned'
    assert store._get('control') is None


def test_discard_unadmitted_retry_exposes_link_and_closes_unleased_parent(live_api):
    client,store,_,_=live_api
    old=store.open_session('old',2)
    store.register('old',[dict(itemId='accepted',filename='a.jpg'),dict(itemId='pending',filename='b.jpg')])
    store.resolve('old','accepted',outcome='accepted',filename='a.jpg',photo_id='photo',processing_revision='rev',required_steps=['face'])
    result=client.post('/upload/waves/live/sessions/unadmitted/discard',json=dict(reason='Discard',resumedFromSessionId='old'))
    assert result.status_code==200 and result.json['resumedFromSessionId']=='old'
    result=client.post('/upload/waves/live/sessions/old/discard',json=dict(reason='Discard'))
    assert result.status_code==200 and result.json['state']=='abandoned'
    assert store._required(store.item_key('old','accepted'))['outcome']=='accepted'
    assert store._required(store.wave_key(old['waveId']))['memberCount']==1
    assert store._required(store.wave_key(old['waveId']))['openSessions']==0


def test_discard_uses_stored_lineage_and_refuses_rebinding_it(live_api):
    client,store,_,_=live_api
    store.open_session('old',1)
    store.open_session('retry',1,resumed_from='old')
    result=client.post('/upload/waves/live/sessions/retry/discard',json=dict(reason='Discard',resumedFromSessionId='wrong'))
    assert result.status_code==409
    assert store._required(store.session_key('retry'))['state']=='open'
    result=client.post('/upload/waves/live/sessions/retry/discard',json=dict(reason='Discard'))
    assert result.status_code==200 and result.json['resumedFromSessionId']=='old'


def test_modern_discard_preserves_live_finalization_then_closes_after_admission(live_api):
    client,store,_,_=live_api
    opened=store.open_session('finalizing',1)
    store.register('finalizing',[dict(itemId='one',filename='one.jpg')])
    item=store._required(store.item_key('finalizing','one'))
    store.table.submit_transaction([store._change(item,dict(item,finalizeLeaseUntil=store.clock()+600))])
    result=client.post('/upload/waves/live/sessions/finalizing/discard',json=dict(reason='Discard'))
    assert result.status_code==409 and 'still in flight' in result.json['error']
    assert store._required(store.session_key('finalizing'))['abandoning']
    assert store._required(store.item_key('finalizing','one'))['outcome']=='reserved'
    store.resolve('finalizing','one',outcome='accepted',filename='one.jpg',photo_id='photo',processing_revision='rev',required_steps=['face'])
    result=client.post('/upload/waves/live/sessions/finalizing/discard',json=dict(reason='Discard'))
    assert result.status_code==200 and result.json['state']=='abandoned'
    assert store._required(store.item_key('finalizing','one'))['outcome']=='accepted'
    assert store._required(store.wave_key(opened['waveId']))['memberCount']==1


def test_artifact_gc_defers_admission_before_tracking_then_allows_same_session(live_api,monkeypatch):
    client,store,_,_=live_api
    policy=store._required('policy')
    store.table.submit_transaction([store._change(policy,dict(policy,gcOwner='gc',gcUntil=store.clock()+600))])
    result=client.post('/upload/waves/live/sessions',json=dict(sessionId='after-gc',declaredCount=1))
    assert result.status_code==409 and result.json['code']=='wave_artifact_cleanup_busy'
    assert result.headers['Retry-After']=='2'
    assert store._get(store.session_key('after-gc')) is None
    from upload_session_registry import Sessions
    assert Sessions(app.upload_sessions_table_client,store.library).get('session!after-gc') is None
    policy=store._required('policy')
    store.table.submit_transaction([store._change(policy,dict(policy,gcOwner='',gcUntil=0))])
    result=client.post('/upload/waves/live/sessions',json=dict(sessionId='after-gc',declaredCount=1))
    assert result.status_code==200 and result.json['state']=='open'


def test_gc_acquiring_after_preflight_still_gets_retryable_admission_error(live_api,monkeypatch):
    client,store,_,_=live_api
    def gc_starts(*args):
        policy=store._required('policy')
        store.table.submit_transaction([store._change(policy,dict(policy,gcOwner='gc',gcUntil=store.clock()+600))])
    monkeypatch.setattr(app.upload_sessions_table_client,'before_commit',gc_starts)
    result=client.post('/upload/waves/live/sessions',json=dict(sessionId='racing-gc',declaredCount=1))
    assert result.status_code==409 and result.json['code']=='wave_artifact_cleanup_busy'
    assert store._get(store.session_key('racing-gc')) is None


def test_destructive_library_cleanup_is_not_classified_as_transient_artifact_gc(live_api):
    client,store,_,_=live_api
    policy=store._required('policy')
    store.table.submit_transaction([store._change(policy,dict(policy,cleanupState='cleaning',gcUntil=store.clock()+600))])
    result=client.post('/upload/waves/live/sessions',json=dict(sessionId='cleaning',declaredCount=1))
    assert result.status_code==409 and result.json.get('code')!='wave_artifact_cleanup_busy'
    assert store._get(store.session_key('cleaning')) is None


@pytest.mark.parametrize('batch',[False,True])
def test_finalize_replay_uses_committed_renamed_binding_without_source_writes(live_api,monkeypatch,batch):
    client,store,metadata,_=live_api
    from upload_wave_shadow import resolve_source
    store.open_session('replay',1)
    store.register('replay',[dict(itemId='i',filename='original.jpg')])
    source=dict(PartitionKey='u',RowKey='renamed.jpg',anonymousImageId='photo',
        processingRevision='revision',fileHash='a'*64,ocr_status='done')
    metadata.create_entity(source)
    parent=resolve_source(store,metadata,'replay','i','accepted','renamed.jpg')
    monkeypatch.setattr(app,'_library_cleanup_block_reason',lambda *_:None)
    monkeypatch.setattr(app,'_mark_fresh_upload_activity',lambda *_:None)
    monkeypatch.setattr(app,'_mark_upload_activity_heartbeat',lambda *_:None)
    monkeypatch.setattr(app,'enqueue_index_build',lambda *a,**k:None)
    monkeypatch.setattr(app,'_queue_ipwork_release_check',lambda *_:None)
    def forbidden(*a,**k):
        pytest.fail('Committed finalize replay must not rewrite metadata or resolve a new filename')
    monkeypatch.setattr(app,'finalize_uploaded_file',forbidden)
    monkeypatch.setattr(app,'read_pending_anonymous_blob',forbidden)
    body=dict(filename='original.jpg',sha256='a'*64,totalSize=123,
        waveSessionId='replay',waveItemId='i',blobName='photo')
    path='/upload/finalize-batch' if batch else '/upload/finalize'
    for _ in range(2):
        response=client.post(path,json=dict(files=[body]) if batch else body)
        assert response.status_code==200,response.json
        entry=response.json['results'][0] if batch else response.json
        assert entry['filename']=='renamed.jpg' and entry['complete']
        assert entry['totalSize']==123
        assert entry['waveResolution']['state']=='closed'
    assert metadata.get_entity('u','renamed.jpg')==source
    assert store._required('session!replay')['resolvedCount']==1
    assert store.status(parent['waveId'])['memberCount']==1


@pytest.mark.parametrize('field,value,expected',[
    ('anonymousImageId','replacement','photoId'),
    ('processingRevision','replacement','processingRevision'),
    ('fileHash','b'*64,'sourceHash'),
])
def test_finalize_replay_rejects_changed_source_before_route(live_api,monkeypatch,field,value,expected):
    client,store,metadata,_=live_api
    from upload_wave_shadow import resolve_source
    store.open_session('changed',1)
    store.register('changed',[dict(itemId='i',filename='a.jpg')])
    metadata.create_entity(dict(PartitionKey='u',RowKey='a.jpg',anonymousImageId='photo',
        processingRevision='revision',fileHash='a'*64))
    resolve_source(store,metadata,'changed','i','accepted','a.jpg')
    metadata.rows['u','a.jpg'][field]=value
    def forbidden(*a,**k):pytest.fail('Changed source must be rejected before finalization')
    monkeypatch.setattr(app,'finalize_uploaded_file',forbidden)
    response=client.post('/upload/finalize',json=dict(filename='a.jpg',sha256='a'*64,
        totalSize=123,waveSessionId='changed',waveItemId='i'))
    assert response.status_code==409
    assert response.json['code']=='wave_binding_conflict'
    assert response.json['fields']==[expected]
    assert 'Retry-After' not in response.headers
    assert store._required(store.item_key('changed','i'))['processingRevision']=='revision'


def test_finalize_binding_mismatch_after_write_is_not_reported_as_transient(live_api,monkeypatch):
    from flask import Blueprint,Flask,jsonify
    from routes.upload_wave_live import install
    from upload_waves import IntakeBindingConflict
    import upload_wave_shadow
    _,store,_,_=live_api
    store.open_session('conflict',1)
    store.register('conflict',[dict(itemId='i',filename='a.jpg')])
    bp=Blueprint('binding_conflict_upload',__name__);install(bp)
    @bp.route('/upload/finalize',methods=['POST'])
    def finalized():return jsonify(complete=True,filename='a.jpg')
    api=Flask('binding_conflict_test');api.register_blueprint(bp)
    def conflict(*a,**k):raise IntakeBindingConflict(['processingRevision','photoId'])
    monkeypatch.setattr(upload_wave_shadow,'resolve_sources',conflict)
    response=api.test_client().post('/upload/finalize',json=dict(filename='a.jpg',
        sha256='a'*64,waveSessionId='conflict',waveItemId='i'))
    assert response.status_code==409
    assert response.json['code']=='wave_binding_conflict'
    assert response.json['fields']==['photoId','processingRevision']
    assert 'Retry-After' not in response.headers


def _complete_wave_with_failed_members(store, metadata, revisions):
    """A finished wave whose members gave up; metadata rows carry the given current revisions."""
    from wave_settlement import settle
    session=store.open_session('s',len(revisions))
    store.register('s',[dict(itemId=f'i{n}',filename=f'p{n}.jpg') for n in range(len(revisions))])
    for n in range(len(revisions)):
        session=store.resolve('s',f'i{n}',outcome='accepted',photo_id=f'photo{n}',processing_revision=f'rev{n}',
                              filename=f'p{n}.jpg',required_steps=['ocr'])
    store.close('s',session['manifestRevision'],'close-s')
    wave=session['waveId']
    for member in store._page(f'e!{wave}!m!'):
        settle(store,wave,member,'failed_exhausted','required_step_retries_exhausted',witness=dict(attempts=3))
    for n,current in enumerate(revisions):
        if current is not None:
            metadata.create_entity(dict(PartitionKey='u',RowKey=f'p{n}.jpg',anonymousImageId=f'photo{n}',
                                        processingRevision=current,processing_state='active'))
    row=store._required(store.wave_key(wave))
    store.table.submit_transaction([store._change(row,dict(row,state='complete',failedMembers=len(revisions)))])
    return wave


def test_owner_can_retry_a_finished_waves_failed_photos_once(live_api,monkeypatch):
    client,store,metadata,library=live_api
    import routes.upload_wave_shadow as routes
    monkeypatch.setattr(routes,'_drive',lambda *args:True)
    retried=[]
    monkeypatch.setattr(app,'_enqueue_processing_steps',
        lambda library,filename,steps,force=False:retried.append((filename,force)) or {s:{'status':'wave_owned'} for s in steps})
    # p0 still on the failed generation, p1 already reprocessed, p2's row is gone.
    wave=_complete_wave_with_failed_members(store,metadata,['rev0','rev1-newer',None])

    listed=client.get('/upload/waves/live/attention').json['waves']
    assert [dict(waveId=w['waveId'],failedMembers=w.get('failedMembers')) for w in listed]==[dict(waveId=wave,failedMembers=3)]

    result=client.post(f'/upload/waves/live/{wave}/repair',json=dict(action='retry-failed')).json
    assert (result['retried'],result['skipped'],result['failedRetries'],result['after'])==(1,2,0,'')
    assert retried==[('p0.jpg',True)]
    # Done once: the wave no longer asks for attention.
    assert client.get('/upload/waves/live/attention').json['waves']==[]


def test_retry_failed_refuses_a_foreign_cursor_and_non_owners(live_api,monkeypatch):
    client,store,metadata,library=live_api
    import routes.upload_wave_shadow as routes
    monkeypatch.setattr(routes,'_drive',lambda *args:True)
    wave=_complete_wave_with_failed_members(store,metadata,['rev0'])
    assert client.post(f'/upload/waves/live/{wave}/repair',json=dict(action='retry-failed',after='wave!x')).status_code==400
    monkeypatch.setattr(app,'library_store',SimpleNamespace(is_owner=lambda account,lib:False))
    assert client.post(f'/upload/waves/live/{wave}/repair',json=dict(action='retry-failed')).status_code==409


# --- Stored photos must never end up outside every wave (2026-11-19) ---------
# A 10k upload stored 51 photos whose wave binding then lost its control-row
# CAS. The browser reported them failed, discard cancelled them, and a resume
# reserved a fresh blob on the finished rows. These pin the server-side proof.

def _stored(metadata, hashes, name, sha, photo):
    metadata.create_entity(dict(PartitionKey='u', RowKey=name, anonymousImageId=photo,
        processingRevision='r-' + photo, fileHash=sha))
    hashes.create_entity(dict(PartitionKey='u', RowKey=sha, filename=name))


def _reserve(store, session, items):
    store.open_session(session, len(items))
    store.register(session, [dict(itemId=item, filename=name) for item, name, _sha in items])
    for item, _name, sha in items:
        if sha:
            store.table.rows[store.partition, store.item_key(session, item)]['sourceHash'] = sha


@pytest.fixture
def hash_index(monkeypatch):
    hashes = RuntimeTable()
    monkeypatch.setattr(app, 'hash_index_table_client', hashes)
    return hashes


def test_browser_failure_report_for_a_stored_photo_joins_the_wave(live_api, hash_index):
    client, store, metadata, _ = live_api
    _stored(metadata, hash_index, 'a.jpg', 'a' * 64, 'pa')
    _stored(metadata, hash_index, 'b-0123abcd.jpg', 'b' * 64, 'pb')
    _stored(metadata, hash_index, 'elsewhere.jpg', 'c' * 64, 'pc')
    _reserve(store, 's', [('a', 'a.jpg', 'a' * 64), ('b', 'b.jpg', 'b' * 64),
                          ('c', 'c.jpg', 'c' * 64), ('d', 'd.jpg', 'd' * 64), ('e', 'e.jpg', '')])
    body = dict(items=[dict(itemId=k, outcome='failed') for k in 'abcde'])
    response = client.post('/upload/waves/live/sessions/s/resolve-batch', json=body)
    assert response.status_code == 200, response.json
    assert sorted((a['itemId'], a['outcome'], a['filename']) for a in response.json['adoptedItems']) == [
        ('a', 'accepted', 'a.jpg'), ('b', 'accepted', 'b-0123abcd.jpg'), ('c', 'duplicate', 'elsewhere.jpg')]
    outcome = lambda item: store._required(store.item_key('s', item))['outcome']
    assert [outcome(k) for k in 'abcde'] == ['accepted', 'accepted', 'duplicate', 'failed', 'failed']
    assert store.status(store._required('session!s')['waveId'])['memberCount'] == 3


def test_stale_hash_index_entry_is_not_proof_of_a_stored_photo(live_api, hash_index):
    client, store, metadata, _ = live_api
    _stored(metadata, hash_index, 'a.jpg', 'a' * 64, 'pa')
    metadata.rows['u', 'a.jpg']['fileHash'] = 'f' * 64  # replaced since indexing
    _reserve(store, 's', [('a', 'a.jpg', 'a' * 64)])
    response = client.post('/upload/waves/live/sessions/s/resolve',
                           json=dict(itemId='a', outcome='failed'))
    assert response.status_code == 200 and 'adoptedItems' not in response.json
    assert store._required(store.item_key('s', 'a'))['outcome'] == 'failed'


def test_unreadable_hash_index_fails_the_report_instead_of_stranding_the_photo(live_api, hash_index, monkeypatch):
    from azure.core.exceptions import AzureError
    client, store, metadata, _ = live_api
    _stored(metadata, hash_index, 'a.jpg', 'a' * 64, 'pa')
    _reserve(store, 's', [('a', 'a.jpg', 'a' * 64)])
    def unavailable(*_args, **_kwargs): raise AzureError('index unavailable')
    monkeypatch.setattr(hash_index, 'get_entity', unavailable)
    response = client.post('/upload/waves/live/sessions/s/resolve-batch',
                           json=dict(items=[dict(itemId='a', outcome='failed')]))
    assert response.status_code == 503
    assert store._required(store.item_key('s', 'a'))['outcome'] == 'reserved'


def test_discard_adopts_stored_reservations_and_cancels_only_unfinished_uploads(live_api, hash_index, monkeypatch):
    client, store, metadata, _ = live_api
    _stored(metadata, hash_index, 'a.jpg', 'a' * 64, 'pa')
    _reserve(store, 's', [('a', 'a.jpg', 'a' * 64), ('b', 'b.jpg', 'b' * 64), ('c', 'c.jpg', '')])
    cleaned = []
    monkeypatch.setattr(app, '_cleanup_failed_upload', lambda library, name: cleaned.append(name))
    manifest = store._required('session!s')['manifestRevision']
    response = client.post('/upload/waves/live/sessions/s/abandon',
                           json=dict(manifestRevision=manifest, reason='Desktop lost'))
    assert response.status_code == 200, response.json
    outcome = lambda item: store._required(store.item_key('s', item))['outcome']
    assert [outcome(k) for k in 'abc'] == ['accepted', 'cancelled', 'cancelled']
    assert sorted(cleaned) == ['b.jpg', 'c.jpg']  # never the stored photo's tracking
    assert store.status(store._required('session!s')['waveId'])['memberCount'] == 1


def test_discard_adopts_a_stored_photo_a_later_upload_left_a_pending_reservation_on(live_api, hash_index, monkeypatch):
    # A later upload of the same filename reserves the finalized row (pendingAnonymousBlob).
    # That must not make adoption raise, or abandonment never completes and the
    # wave stays collecting (2026-11-20, wave 43c98a86).
    client, store, metadata, _ = live_api
    _stored(metadata, hash_index, 'a.jpg', 'a' * 64, 'pa')
    metadata.rows['u', 'a.jpg']['pendingAnonymousBlob'] = 'later-reservation'
    _reserve(store, 's', [('a', 'a.jpg', 'a' * 64), ('b', 'b.jpg', 'b' * 64)])
    monkeypatch.setattr(app, '_cleanup_failed_upload', lambda library, name: None)
    manifest = store._required('session!s')['manifestRevision']
    response = client.post('/upload/waves/live/sessions/s/abandon',
                           json=dict(manifestRevision=manifest, reason='Lease expired'))
    assert response.status_code == 200, response.json
    outcome = lambda item: store._required(store.item_key('s', item))['outcome']
    assert [outcome(k) for k in 'ab'] == ['accepted', 'cancelled']


def test_lease_expiry_adopts_stored_reservations_before_cancelling(live_api, hash_index):
    import time
    from upload_session_registry import Sessions
    from upload_session_fakes import RegistryTable
    from routes.upload_wave_shadow import stored_reservation_adopter
    _client, live_store, metadata, _ = live_api
    now = [time.time()]
    store = ShadowWaves(live_store.table, 'u', clock=lambda: now[0])
    directory = Sessions(RegistryTable(), store.library, clock=store.clock)
    _stored(metadata, hash_index, 'a.jpg', 'a' * 64, 'pa')
    directory.track('s')
    store.open_session('s', 2, lease_seconds=300)
    store.register('s', [dict(itemId='a', filename='a.jpg'), dict(itemId='b', filename='b.jpg')])
    for item, sha in (('a', 'a' * 64), ('b', 'b' * 64)):
        store.table.rows[store.partition, store.item_key('s', item)]['sourceHash'] = sha
    now[0] += 3600  # the browser went away; no heartbeat renews the lease
    directory.reconcile(store, lambda *_: None, adopt=stored_reservation_adopter(store))
    outcome = lambda item: store._required(store.item_key('s', item))['outcome']
    assert [outcome(k) for k in 'ab'] == ['accepted', 'cancelled']
    assert store._required('session!s')['state'] == 'abandoned'


def test_resumed_init_for_already_stored_bytes_answers_without_reserving(live_api, hash_index, monkeypatch):
    client, store, metadata, _ = live_api
    _stored(metadata, hash_index, 'a-0123abcd.jpg', 'a' * 64, 'pa')
    _reserve(store, 's', [('a', 'a.jpg', '')])
    monkeypatch.setattr(app, '_library_cleanup_block_reason', lambda *_: None)
    monkeypatch.setattr(app, '_mark_upload_activity_heartbeat', lambda *_: None)
    def forbidden(*_a, **_k): pytest.fail('A stored source must not get a new blob reservation')
    monkeypatch.setattr(app, 'reset_upload_tracking_and_reserve_blob', forbidden)
    response = client.post('/upload/init', json=dict(filename='a.jpg', totalSize=10, sha256='a' * 64,
        directToBlob=True, uploadId='earlier-upload', waveSessionId='s', waveItemId='a'))
    assert response.status_code == 200, response.json
    assert response.json['alreadyStored'] and response.json['filename'] == 'a-0123abcd.jpg'
    assert 'blobUrl' not in response.json
    assert 'pendingAnonymousBlob' not in metadata.get_entity('u', 'a-0123abcd.jpg')
