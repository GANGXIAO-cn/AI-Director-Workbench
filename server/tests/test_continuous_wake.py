"""Recovery acceptance with isolated SQLite state and simulated providers only."""
from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from helpers import Env
from workbench.db import transaction, dumps, new_id
from workbench.continuous import Halt
from workbench.continuous_images import MaterialWait, generated_count
from workbench.images import INTERRUPTED_IMAGE, TRANSPORT_FAILURE, ImageOutcome
from workbench.executors.base import ExecOutcome
from workbench.service import Workbench
from workbench.app import create_app
from test_image_assess import fixture
from test_continuous_images import image_reply


def run_record(env,eid,state='running',**fields):
    wb=env.wb
    from workbench.stressrepairs import adopted
    with transaction(wb.db_path) as db:
        cid=new_id()
        cursor=dict(base=adopted(db,eid),ownedRuns=[],queue=[],attempts={},rounds={},stressReports=0,
                    userStamp=wb._continuous_user_stamp(db,eid,[]),**fields)
        db.execute('INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                   (cid,eid,'delivery',state,dumps(cursor),wb.clock(),wb.clock()))
    return cid


def stop(wb,cid,blocks):
    with pytest.raises(Halt):wb._continuous_problem(cid,'等待恢复',blocks=blocks)


@pytest.mark.parametrize('pause_after_wake',[False,True])
def test_wake_during_worker_exit_is_consumed_once(tmp_path,monkeypatch,pause_after_wake):
    from threading import Event
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    finishing=Event();release=Event();calls=[]
    def advance(run_id):
        calls.append(run_id)
        if len(calls)==1:
            stop(wb,cid,[wb._recovery_block('need:fork','transient',role='expert')])
            finishing.set()
            assert release.wait(5)
        return wb._continuous_record(cid)
    monkeypatch.setattr(wb,'_run_continuous',advance)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old=pool.submit(wb._advance_continuous,cid)
        try:
            assert finishing.wait(5)
            assert wb.changed_continuous_runs(wb.clock()+61)==[cid]
            for _ in range(2):
                assert wb._advance_continuous(cid)['state']=='running'
            if pause_after_wake:
                wb._continuous_update(cid,state='paused')
        finally:
            release.set()
        old.result(5)
    assert calls==[cid]*(1 if pause_after_wake else 2)


def test_one_image_rule_timeout_resumes_candidate_without_blocking_other_images(tmp_path,monkeypatch):
    from workbench import expertrules
    from workbench.videoreview import MediaCallError
    env,eid,_=fixture(tmp_path);wb=env.wb
    items=[dict(id=k,kind='prop',title=k,description=k,imagePrompt=k,evidenceStatus='planned')
           for k in ('fork','tray')]
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=items),'two-props')
    original=expertrules.inspect_item
    def inspect(data,item,selection):
        if item['subject']=='fork':
            raise MediaCallError('专家调用超时')
        return original(data,item,selection)
    cid=run_record(env,eid)
    with monkeypatch.context() as patch:
        patch.setattr(expertrules,'inspect_item',inspect)
        with pytest.raises(Halt):
            wb._continuous_images(cid)
    assert wb._need(eid,'tray')['adopted_version_id']
    pending=wb._need(eid,'fork')
    assert not pending['adopted_version_id'] and len(pending['candidates'])==1
    wb._continuous_cursor(cid,progress=dict(current=0,total=2))
    assert wb.continuous_view(eid)['run']['cursor']['progress']==dict(current=1,total=2)
    assert wb.changed_continuous_runs(wb.clock()+61)==[cid]
    assert wb._continuous_images(cid)
    assert wb._need(eid,'fork')['adopted_version_id']==pending['candidates'][0]
    assert len(wb.episode_batches(eid))==2


def test_historical_display_number_does_not_block_valid_image(tmp_path):
    from workbench import expertrules
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    with transaction(wb.db_path) as db:
        expertrules.register(db,eid,'assets','bell','previous','门铃',number=8)
    env.codex.rule_verdict=lambda req:dict(action='pause',reason='门铃已到第九版')
    assert wb._continuous_images(cid)
    need = wb._need(eid, 'bell')
    assert len(need['candidates']) == 1 and need['adopted_version_id'] == need['candidates'][0]
    assert wb._continuous_record(cid)['state'] == 'running'
    assert wb._continuous_images(cid)
    assert env.images.sent == 1 and not any(req.purpose == 'expert_rule' for req in env.codex.calls)
    assert wb.changed_continuous_runs(wb.clock()+61)==[]


def auth_failure(req):
    return ExecOutcome(False,error_class='authentication',diagnostic='authentication required')


def test_restart_resumes_running_but_not_director_pause(tmp_path,monkeypatch):
    env=Env(tmp_path);_,eid=env.new_episode()
    a=run_record(env,eid)
    _,other=env.new_episode(code='E02');b=run_record(env,other)
    env.wb.pause_continuous(b)
    wb=Workbench(env.wb.store.root,env.wb.executors,image_providers=env.wb.image_providers_map)
    calls=[]
    monkeypatch.setattr(wb,'_advance_continuous',lambda cid:calls.append(cid))
    create_app(wb,inline_worker=True)
    assert calls==[a]
    assert wb._continuous_record(b)['state']=='paused'
    assert wb._continuous_record(b)['reason']=='已暂停，可继续'
    assert not wb._continuous_record(a)['cursor'].get('resumeAfterRestart')


@pytest.mark.parametrize('edit',[False,True])
@pytest.mark.parametrize('error',[INTERRUPTED_IMAGE,TRANSPORT_FAILURE])
def test_interrupted_image_new_batch_and_edit_refund(tmp_path,edit,error):
    env,eid,vid=fixture(tmp_path);wb=env.wb
    cid=run_record(env,eid);wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    need=wb._need(eid,'bell')
    env.images.remote_status=True;env.images.script=['timeout']
    if edit:
        wb._image_state(cid,'bell',edits=1)
        with transaction(wb.db_path) as db:db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],vid))
    with pytest.raises(MaterialWait):wb._image_generate(cid,need,edit=dict(prompt='修正门铃',versionId=vid,n=1) if edit else None)
    old=wb._image_state(cid,'bell')['pendingBatch']
    env.images.inspect=lambda _:ImageOutcome('failed',error=error)
    wb.settle_unknown_requests([old])
    assert wb.batch_view(old)['requests'][0]['error']==error
    wb._image_generate(cid,wb._need(eid,'bell'))
    state=wb._image_state(cid,'bell')
    assert state['attempts'][-1]['interrupted'] and generated_count(state['attempts'])==0
    if edit:assert state['edits']==0
    wb._image_generate(cid,wb._need(eid,'bell'))
    batches=wb.episode_batches(eid)
    assert len(batches)==2 and env.images.sent==2
    assert all(not r.get('replaces_id') for b in batches for r in wb.batch_view(b['id'])['requests'])


def test_auth_recovery_limit_and_manual_reset(tmp_path,monkeypatch):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    env.codex.script=[auth_failure]*20
    result=wb.start_continuous(eid,command_id='start');cid=result['id']
    assert result['cursor']['blocks'][0]['kind']=='auth'
    monkeypatch.setattr(wb,'executor_identity',lambda provider:dict(authenticated=True))
    now=wb.clock()
    for i in range(3):
        assert wb.changed_continuous_runs(now+61*i)==[cid]
        wb._advance_continuous(cid)
    assert wb.changed_continuous_runs(now+500)==[]
    assert list(wb._continuous_record(cid)['cursor']['wakeCounts'].values())==[3]
    assert wb._continuous_record(cid)['state']=='failed'  # no further probes or manual retry loop


def test_paused_choice_and_missing_do_not_wake(tmp_path,monkeypatch):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    b=wb._recovery_block('run:story:create','auth',provider='codex',role='create')
    cid=run_record(env,eid,'paused',blocks=[b])
    monkeypatch.setattr(wb,'executor_identity',lambda provider:dict(authenticated=True))
    assert wb.changed_continuous_runs()==[]
    import sqlite3
    for forbidden in ('waiting_choice','blocked'):
        with pytest.raises(sqlite3.IntegrityError):wb._continuous_update(cid,state=forbidden)
    assert wb._continuous_record(cid)['state']=='paused'


def test_only_ready_item_executes(tmp_path,monkeypatch):
    env,eid,_=fixture(tmp_path);wb=env.wb
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=[dict(id=k,kind='prop',title=k,description=k,imagePrompt=k,sceneIds=['场01']) for k in ('bell','other')]),'two')
    cid=run_record(env,eid)
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    auth=wb._recovery_block('need:bell','auth',provider='codex',role='image_assess')
    image=wb._recovery_block('need:other','image_wait',role='image',batchIds=['finished'])
    wb._continuous_cursor(cid,blocks=[auth,image],stoppedNeeds=[dict(key='bell',title='bell',reason='登录失效',**{k:auth[k] for k in ('kind','provider','role','batchIds','resetsAt')})])
    wb._continuous_update(cid,state='waiting_external')
    monkeypatch.setattr(wb,'_recovery_probes',lambda snapshots,now:dict(identity={'codex':False},batches={'finished':True}))
    calls=[]
    def run_round(cid,need,parallel=False):
        calls.append(need['need_key'])
        wb.set_asset_need(eid,need['need_key'],need['revision'],'text_only','finish-'+need['need_key'])
    monkeypatch.setattr(wb,'_image_need_round',run_round)
    monkeypatch.setattr(wb,'_image_fill_records',lambda cid:True)
    assert wb.changed_continuous_runs()==[cid]
    with pytest.raises(Halt):wb._continuous_images(cid)
    assert calls==['other']
    assert wb._continuous_record(cid)['cursor']['wakeCounts'][auth['id']]==0
    monkeypatch.setattr(wb,'_recovery_probes',lambda snapshots,now:dict(identity={'codex':True},batches={}))
    assert wb.changed_continuous_runs()==[cid]
    assert wb._continuous_images(cid)
    assert calls==['other','bell']


def parked_batch(tmp_path):
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    env.images.remote_status=True;env.images.script=['timeout']
    with pytest.raises(MaterialWait):wb._image_generate(cid,wb._need(eid,'bell'))
    bid=wb._image_state(cid,'bell')['pendingBatch']
    return env,eid,cid,bid


def test_reconciled_batch_wakes_and_adopts(tmp_path):
    env,eid,cid,bid=parked_batch(tmp_path);wb=env.wb
    stop(wb,cid,[wb._recovery_block('need:bell','image_wait',role='image',batchIds=[bid])])
    req=wb.batch_view(bid)['requests'][0]
    wb.reconcile_request(req['id'],'not_executed')
    wb.resubmit_request(req['id'],'resubmit');wb.execute_batch(bid)
    assert wb.changed_continuous_runs()==[cid]
    env.codex.script=[lambda req:image_reply(req)]*10
    assert wb._image_need_round(cid,wb._need(eid,'bell')) is None
    assert wb._need(eid,'bell')['adopted_version_id']


def test_interrupted_text_has_separate_retry_budget(tmp_path,monkeypatch):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb;cid=run_record(env,eid)
    rid=wb.create_task(eid,'story','起草故事',command_id='task')['runId']
    with transaction(wb.db_path) as db:db.execute("UPDATE run SET status='failed',reason='服务重启时中断' WHERE id=?",(rid,))
    observed=[];original=wb.execute_run
    def execute(rid):
        observed.append(dict(wb._continuous_record(cid)['cursor'].get('retried',{})))
        return original(rid)
    monkeypatch.setattr(wb,'execute_run',execute)
    env.codex.script=[auth_failure]
    wb._continuous_execute(cid,rid)
    assert observed[0]=={} and observed[1]
    assert len(wb._continuous_record(cid)['cursor']['restartRetries'])==1


def test_real_image_failure_counts_two_attempts(tmp_path):
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    env.images.script=['insufficient']*5
    env.codex.script=[lambda req:dict(ids=[],reason='无适用图') if req.purpose=='progress_expert' else image_reply(req,'blocked')]*20
    wait=wb._image_need_round(cid,wb._need(eid,'bell'))
    attempts=wb._image_state(cid,'bell')['attempts']
    assert env.images.sent==1 and generated_count(attempts)==1
    assert all(not a.get('interrupted') and 'insufficient_quota' in a['result'] for a in attempts)
    assert wait['kind']=='quota'


def test_running_failed_batch_wakes(tmp_path):
    env,eid,cid,bid=parked_batch(tmp_path);wb=env.wb
    wb._continuous_cursor(cid,waits={'bell':dict(running=True)})
    env.images.inspect=lambda _:ImageOutcome('failed',error=INTERRUPTED_IMAGE)
    assert wb.changed_continuous_runs()==[cid]
    assert wb.batch_view(bid)['state']=='failed'
    wb._image_generate(cid,wb._need(eid,'bell'))
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(wb.episode_batches(eid))==2


def test_timer_and_post_claim_once(tmp_path,monkeypatch):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb;cid=run_record(env,eid)
    stop(wb,cid,[wb._recovery_block('run:story:create','auth',provider='codex',role='create')])
    barrier=threading.Barrier(2)
    def probe(*args):
        barrier.wait(timeout=10)
        return dict(identity={'codex':True},batches={})
    monkeypatch.setattr(wb,'_recovery_probes',probe)
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:wb.changed_continuous_runs(),range(2)))
    assert sum(results,[])==[cid]
    assert list(wb._continuous_record(cid)['cursor']['wakeCounts'].values())==[1]


def test_quota_restop_preserves_spacing(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb;cid=run_record(env,eid)
    wb.clock=lambda:10000
    b=wb._recovery_block('run:story:create','quota',provider='codex',role='create')
    stop(wb,cid,[b]);assert wb.changed_continuous_runs(11800)==[cid]
    stop(wb,cid,[wb._recovery_block('run:story:create','quota',provider='codex',role='create')])
    assert wb._continuous_record(cid)['cursor']['blocks'][0]['lastTry']==11800
    assert wb.changed_continuous_runs(11830)==[]
    assert wb.changed_continuous_runs(13599)==[]
    assert wb.changed_continuous_runs(13600)==[cid]


def test_serial_temporary_stop_keeps_other_counts(tmp_path):
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    x=wb._recovery_block('need:other','auth',provider='codex',role='image_assess')
    wb._continuous_cursor(cid,blocks=[x],wakeCounts={x['id']:2})
    rid=wb.create_task(eid,'story','起草故事',command_id='task')['runId']
    wb._image_state(cid,'bell',parkedQueue=[rid]);env.codex.script=[auth_failure]*3
    wait=wb._image_need_round(cid,wb._need(eid,'bell'),parallel=False)
    c=wb._continuous_record(cid)['cursor']
    assert c['blocks']==[x] and c['wakeCounts']=={x['id']:2} and 'pendingBlocks' not in c
    y=wb._recovery_block('need:bell',**wait)
    stop(wb,cid,[x,y])
    assert wb._continuous_record(cid)['cursor']['wakeCounts'][x['id']]==2


def test_parallel_need_adopts_without_review(tmp_path):
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    wb._image_generate(cid,wb._need(eid,'bell'))
    before=len(env.codex.calls)
    assert wb._image_need_round(cid,wb._need(eid,'bell'),parallel=True) is None
    assert len(env.codex.calls)==before and wb._need(eid,'bell')['adopted_version_id']


def test_repeated_image_transport_losses_stop(tmp_path):
    env,eid,_=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    env.images.script=['timeout']*10
    env.codex.script=[lambda req:dict(ids=[],reason='无适用图')]*10
    wait=wb._image_need_round(cid,wb._need(eid,'bell'))
    assert env.images.sent==1 and wait['kind'] in ('image_wait','transient')


def test_auth_switch_uses_new_executor(tmp_path,monkeypatch):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    env.codex.script=[auth_failure]*10
    result=wb.start_continuous(eid,command_id='start');cid=result['id']
    monkeypatch.setattr(wb,'executor_identity',lambda provider:dict(authenticated=False))
    monkeypatch.setattr(wb,'_stage_executors',lambda db,eid,stage:{'create':{'provider':'antigravity'}})
    assert wb.changed_continuous_runs()==[cid]
    wb._continuous_execute(cid)
    with env.db() as db:
        assert db.execute("SELECT 1 FROM run WHERE provider='antigravity' AND purpose='create' AND status='succeeded'").fetchone()
    assert not wb._continuous_record(cid)['cursor']['queue']


def test_restart_does_not_hold_items_from_an_older_stop(tmp_path):
    """Claude 复查：重启恢复不是“只认领部分受阻项”，旧停下留下的条目受阻项不能把条目挂起。"""
    import json
    from workbench.db import transaction
    from workbench.db import dumps
    from helpers import Env
    env=Env(tmp_path);pid,eid=env.new_episode()
    run=env.wb.start_continuous(eid,target_stage='stress',command_id='start')
    cursor=env.wb._continuous_record(run['id'])['cursor']
    cursor['blocks']=[dict(id='need:bell|auth|codex',scope='need:bell',kind='auth',provider='codex',role='image_assess',batchIds=[],resetsAt=None,at=1,lastTry=None)]
    cursor['resumeAfterRestart']=True
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE continuous_run SET state='running',pause_requested=0,cursor=? WHERE id=?",(dumps(cursor),run['id']))
        assert env.wb._claim_resume(db,run['id'],auto=[])==run['id']
    assert env.wb._continuous_record(run['id'])['cursor'].get('autoScope') is None


def test_future_quota_hint_cannot_postpone_deadline(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    b=wb._recovery_block('run:story:create','quota',resetsAt=wb.clock()+86400*365)
    cid=run_record(env,eid,'waiting_external',blocks=[b])
    assert not wb.changed_continuous_runs(b['at']+86401)
    assert wb._continuous_record(cid)['state']=='failed'


def test_unqueryable_submission_never_reissued_even_when_wait_expires(tmp_path):
    env,eid,cid,bid=parked_batch(tmp_path);wb=env.wb
    env.images.remote_status=False
    b=wb._recovery_block('need:bell','image_wait',batchIds=[bid])
    stop(wb,cid,[b])
    original=wb.batch_view(bid)['requests'][0]['id']
    for elapsed in (5,90,7201):
        assert wb.changed_continuous_runs(b['at']+elapsed)==[]
    req,=wb.batch_view(bid)['requests']
    assert req['id']==original and req['state']=='unknown' and env.images.sent==1
    assert wb._continuous_record(cid)['state']=='failed'


def recoverable_direct_batch(tmp_path):
    env,eid,cid,bid=parked_batch(tmp_path)
    # Only the direct provider explicitly declares a finished, unretrievable call.
    env.images.cannot_retrieve=lambda _:True
    stop(env.wb,cid,[env.wb._recovery_block('need:bell','image_wait',batchIds=[bid])])
    return env,eid,cid,bid


@pytest.mark.parametrize('previous_state', ['submitted', 'unknown'])
@pytest.mark.parametrize('saved_result', [False, True])
def test_restart_recovers_interrupted_direct_image_receipt(tmp_path, previous_state, saved_result):
    from workbench.apiimages import OpenAIImageAPIProvider
    from workbench.images import png_bytes

    env, _, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    provider = OpenAIImageAPIProvider(wb.store.root / 'image-api')
    wb.image_providers_map[provider.name] = provider
    batch = wb.batch_view(bid)
    request, = batch['requests']
    job = provider.root / request['local_request_id']
    job.mkdir(parents=True)
    (job / 'receipt.json').write_text(dumps(dict(state='unknown')))
    if saved_result:
        (job / 'result.png').write_bytes(png_bytes(*map(int, batch['size'].split('x'))))

    with transaction(wb.db_path) as db:
        db.execute('UPDATE image_batch SET provider=? WHERE id=?', (provider.name, bid))
        db.execute('UPDATE image_request SET state=?,error=?,ended_at=NULL WHERE id=?',
                   (previous_state, 'interrupted' if previous_state == 'unknown' else None, request['id']))
    wb.mark_interrupted_requests()
    original, = wb.batch_view(bid)['requests']
    assert original['state'] == 'unknown' and original['ended_at'] is not None
    assert wb.changed_continuous_runs(original['ended_at'] + 29) == ([cid] if saved_result else [])
    assert wb.changed_continuous_runs(original['ended_at'] + 31) == []
    requests = wb.batch_view(bid)['requests']
    if saved_result:
        assert len(requests) == 1 and requests[0]['state'] == 'succeeded'
    else:
        original, = requests
        assert original['state'] == 'unknown' and original['error'] == 'interrupted'
        assert not original['replaced'] and env.images.sent == 1
        (job/'result.png').write_bytes(png_bytes(*map(int,batch['size'].split('x'))))
        assert wb.changed_continuous_runs(original['ended_at'] + 65) == [cid]
        recovered, = wb.batch_view(bid)['requests']
        assert recovered['state'] == 'succeeded' and recovered['id'] == original['id']


def test_lost_image_replacement_wakes_once_and_keeps_original(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    old=wb.batch_view(bid)['requests'][0]
    assert wb.changed_continuous_runs(old['ended_at']+29)==[]
    now=old['ended_at']+31
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _:wb.changed_continuous_runs(now),range(2)))
    before=wb.batch_view(bid)
    assert len(before['requests'])==2
    original,replacement=before['requests']
    assert original['state']=='unknown' and original['replaced']
    assert replacement['replaces_id']==old['id'] and replacement['state']=='pending'
    assert env.images.sent==1  # recovery only queues; normal workflow dispatches
    from workbench.errors import Conflict
    need=wb._need(eid,'bell')
    assert need['request']['state']=='pending'
    with pytest.raises(Conflict):
        wb.adopt_asset_needs(eid,{'bell':dict(versionId='not-yet-returned',revision=need['revision'])},'too-early')
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert wb.batch_view(bid)['state']=='completed' and env.images.sent==2
    assert wb.changed_continuous_runs(now+90)==[]
    assert len(wb.batch_view(bid)['requests'])==2
    assert wb._image_state(cid,'bell')['pendingBatch'] is None
    # Reproduce E26: original remains unknown, replacement succeeds, then adoption
    # and final image completion must both proceed without another model call.
    need=wb._need(eid,'bell')
    assert need['request'] is None
    with pytest.raises(Conflict):
        wb.adopt_asset_needs(eid,{'bell':dict(versionId=need['candidates'][-1],revision=need['revision']-1)},'stale-revision')
    calls=len(env.codex.calls)
    assert wb._image_need_round(cid,need) is None
    assert wb._need(eid,'bell')['adopted_version_id']==wb.batch_view(bid)['requests'][-1]['asset_version_id']
    assert wb._image_fill_records(cid)
    assert len(env.codex.calls)==calls and env.images.sent==2
    assert wb.batch_view(bid)['requests'][0]['state']=='unknown'


@pytest.mark.parametrize('failures',[1,3])
def test_storage_conflict_retries_without_creative_repair_or_receipt_reset(tmp_path,monkeypatch,failures):
    from workbench.errors import Conflict
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    cid=run_record(env,eid,stage='asset_design',phase='images',
                   promptCandidate='saved-candidate',finishingReceipt={'saved':True})
    before=wb._continuous_record(cid)['cursor']
    attempts=[]
    def save(_):
        attempts.append(1)
        if len(attempts)<=failures:raise Conflict('条目已更新，请重新核对')
        wb._continuous_update(cid,state='done',reason='已保存')
        raise Halt()
    monkeypatch.setattr(wb,'_continuous_settle_report_impacts',save)
    result=wb._advance_continuous(cid)
    assert result['state']==('done' if failures==1 else 'failed')
    assert len(attempts)==(2 if failures==1 else 3)
    assert not env.codex.calls and not result['cursor'].get('nextRepair')
    assert not result['cursor'].get('repairHistory') and not result['cursor'].get('pendingUserChange')
    for key in ('base','promptCandidate','finishingReceipt','ownedRuns'):
        assert result['cursor'][key]==before[key]
    if failures==3:assert '未派发改稿' in result['reason']


def test_legacy_storage_repair_is_not_sent_to_writer(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    repair=dict(stage='asset_design',method='simplify',reason='同一基版多次发生写入冲突：条目已更新，请重新核对')
    cid=run_record(env,eid,nextRepair=repair)
    wb._expert_repair_step(cid)
    assert wb._continuous_record(cid)['cursor']['nextRepair'] is None
    assert not env.codex.calls


def test_lost_image_retry_limit_survives_recovery_and_stops_waiting(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    env.images.script=['timeout']*3
    for n in range(2):
        latest=wb.batch_view(bid)['requests'][-1]
        assert wb.changed_continuous_runs(latest['ended_at']+100*(n+1))==[cid]
        with pytest.raises(MaterialWait):wb._image_generate(cid,wb._need(eid,'bell'))
        stop(wb,cid,[wb._recovery_block('need:bell','image_wait',batchIds=[bid])])
    latest=wb.batch_view(bid)['requests'][-1]
    assert wb.changed_continuous_runs(latest['ended_at']+500)==[]
    assert wb._continuous_record(cid)['state']=='failed'
    assert '补发 2 次' in wb._continuous_record(cid)['reason']
    assert env.images.sent==3 and len(wb.batch_view(bid)['requests'])==3
    assert all(r['state']=='unknown' for r in wb.batch_view(bid)['requests'])
    assert wb._need(eid,'bell')['request']['state']=='unknown'  # the last unresolved attempt still blocks


def test_pausing_after_probe_snapshot_prevents_image_replacement(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    snapshot=wb._continuous_record(cid)
    wb.pause_continuous(cid)
    assert wb._retry_unretrievable_images([snapshot],wb.clock()+7201)==(set(),set())
    assert len(wb.batch_view(bid)['requests'])==1 and env.images.sent==1


def test_saved_original_image_is_recovered_before_replacement(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    from workbench.images import png_bytes
    width,height=map(int,wb.batch_view(bid)['size'].split('x'))
    env.images.inspect=lambda _:ImageOutcome('succeeded',png_bytes(width,height))
    assert wb.changed_continuous_runs(wb.clock()+7201)==[cid]
    assert wb.batch_view(bid)['state']=='completed'
    assert len(wb.batch_view(bid)['requests'])==1 and env.images.sent==1


def test_late_original_does_not_replace_new_image(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    old=wb.batch_view(bid)['requests'][0]
    assert wb.changed_continuous_runs(wb.clock()+7201)==[cid]
    wb._image_generate(cid,wb._need(eid,'bell'))
    current=wb._need(eid,'bell')['candidates']
    from workbench.images import png_bytes
    b=wb.batch_view(bid)
    assert not wb._land(bid,old['id'],ImageOutcome('succeeded',png_bytes(64,64)),b,b['spec']['items'][0])
    assert wb._need(eid,'bell')['candidates']==current


def test_pending_image_replacement_is_recovered_after_restart(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    now=wb.clock()+7201
    snapshot=wb._continuous_record(cid)
    assert wb._retry_unretrievable_images([snapshot],now)==({bid},set())
    assert wb.changed_continuous_runs(now)==[cid]
    assert len(wb.batch_view(bid)['requests'])==2 and env.images.sent==1


def test_live_image_request_never_gets_replacement(tmp_path):
    env,eid,cid,bid=recoverable_direct_batch(tmp_path);wb=env.wb
    with transaction(wb.db_path) as db:
        db.execute("UPDATE image_request SET state='submitted',ended_at=NULL WHERE batch_id=?",(bid,))
    assert wb._retry_unretrievable_images([wb._continuous_record(cid)],wb.clock()+7201)==(set(),set())
    assert len(wb.batch_view(bid)['requests'])==1


def test_transport_retry_only_draws_missing_item(tmp_path,monkeypatch):
    env,eid,_=fixture(tmp_path)
    wb=env.wb
    assets=[dict(id=k,kind='prop',title=k,description=k,imagePrompt=k) for k in ('bell','lamp')]
    env.save_adopt(eid,'asset_design',dict(assets=assets),'two-props')
    cid=run_record(env,eid)
    submit=env.images.submit
    calls=[]
    def draw(req):
        # Trigger the same transport error only on the approved complete order.
        name = req['prompt'].split('\n',1)[0]
        assert req['prompt'] == name + '\n全图无字。画面无任何文字。'
        calls.append(name)
        if name=='bell' and calls.count('bell')==1:
            return ImageOutcome('failed',error=TRANSPORT_FAILURE)
        return submit(req)
    monkeypatch.setattr(env.images,'submit',draw)
    monkeypatch.setattr(wb,'_image_fill_records',lambda cid:True)
    with pytest.raises(Halt):wb._continuous_images(cid)
    lamp=wb._need(eid,'lamp')['adopted_version_id']
    bell=wb._need(eid,'bell')
    assert lamp and not bell['adopted_version_id'] and bell['decision']!='text_only'
    blocked_at=wb._continuous_record(cid)['cursor']['blocks'][0]['at']
    assert wb.changed_continuous_runs(blocked_at+29)==[]
    assert wb.changed_continuous_runs(blocked_at+30)==[cid]
    assert wb._continuous_images(cid)
    assert wb._need(eid,'bell')['adopted_version_id'] and wb._need(eid,'lamp')['adopted_version_id']==lamp
    assert sorted(calls)==['bell','bell','lamp']
    import json
    from workbench.executors.fake import sections
    reviewed=[json.loads(sections(req.prompt)['judgment_materials'])['imagePromptCheck']
              for req in env.codex.calls if '07 付费前逐卡核对' in req.prompt]
    assert sorted(item['key'] for item in reviewed)==['bell','lamp']
    assert all(item['full']==item['key']+'\n全图无字。画面无任何文字。' for item in reviewed)


def test_quota_wait_honors_director_model_change_on_same_provider(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    _,eid=env.new_episode(plan={'create':{'provider':'codex','model':'original'},'review':{'provider':'codex'}})
    cid=run_record(env,eid,stage='story')
    env.codex.script=[lambda req:ExecOutcome(False,error_class='quota',quota_resets_at='in 12h')]
    rid=wb.create_task(eid,'story','写稿')['runId']
    with pytest.raises(Halt):
        wb._continuous_execute(cid,rid)
    assert wb.changed_continuous_runs()==[]
    wb.save_stage_executor(env.art(eid,'story')['id'],'create','codex','replacement')
    assert wb.changed_continuous_runs()==[cid]
    wb._continuous_execute(cid)
    assert [r.model for r in env.codex.calls if r.purpose!='expert_rule']==['original','replacement']


def test_pause_during_quota_failure_enters_paused_not_waiting_external(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    cid=run_record(env,eid,stage='story')
    def pause_then_quota(req):
        wb.pause_continuous(cid)
        return ExecOutcome(False,error_class='quota',quota_resets_at='in 1h')
    env.codex.script=[pause_then_quota]
    rid=wb.create_task(eid,'story','写稿')['runId']
    with pytest.raises(Halt):
        wb._continuous_execute(cid,rid)
    rec=wb._continuous_record(cid)
    assert rec['state']=='paused' and rec['pause_requested']==1
    assert wb.changed_continuous_runs()==[]
    env.codex.script=[]
    resumed=wb.resume_continuous(cid,command_id='resume-after-pause-quota')
    assert resumed['pause_requested']==0


def test_atomic_update_coerces_waiting_external_when_pause_requested(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    cid=run_record(env,eid,stage='story')
    wb.pause_continuous(cid)
    wb._continuous_update(cid,state='waiting_external',reason='执行器额度用完，等待自动恢复')
    rec=wb._continuous_record(cid)
    assert rec['state']=='paused' and '已按你的要求暂停' in (rec['reason'] or '')


def test_stale_waiting_external_with_pause_requested_self_heals(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    cid=run_record(env,eid,'waiting_external',blocks=[wb._recovery_block('run:story:create','quota',provider='codex',role='create',resetsAt=wb.clock()-60)])
    with transaction(wb.db_path) as db:
        db.execute('UPDATE continuous_run SET pause_requested=1 WHERE id=?',(cid,))
    assert wb.changed_continuous_runs()==[]
    assert wb._continuous_record(cid)['state']=='paused'
    # Also verify startup recovery heals legacy rows directly.
    with transaction(wb.db_path) as db:
        db.execute("UPDATE continuous_run SET state='waiting_external',pause_requested=1 WHERE id=?",(cid,))
    wb2=Workbench(env.wb.store.root,env.wb.executors,image_providers=env.wb.image_providers_map)
    assert wb2._continuous_record(cid)['state']=='paused'


def test_pause_during_waiting_run_finalizes_when_run_ends(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    rid=wb.create_task(eid,'story','写稿')['runId']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET status='running' WHERE id=?",(rid,))
    cid=run_record(env,eid,'running',waitingRun=rid)
    wb._continuous_cursor(cid,queue=[rid])
    wb.pause_continuous(cid)
    assert wb.changed_continuous_runs()==[]
    assert wb._continuous_record(cid)['state']=='running'
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET status='succeeded' WHERE id=?",(rid,))
    assert wb.changed_continuous_runs()==[]
    assert wb._continuous_record(cid)['state']=='paused'


def test_manual_retry_success_wakes_waiting_external_before_reset(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    cid=run_record(env,eid,stage='story')
    env.codex.script=[lambda req:ExecOutcome(False,error_class='quota',quota_resets_at='in 12h')]
    rid=wb.create_task(eid,'story','写稿')['runId']
    with pytest.raises(Halt):
        wb._continuous_execute(cid,rid)
    assert wb._continuous_record(cid)['state']=='waiting_external'
    assert wb.changed_continuous_runs()==[]
    env.codex.script=[]
    retry_id=wb.retry_run(rid,command_id='manual-retry-early')['runId']
    wb.execute_run(retry_id)
    assert wb.changed_continuous_runs()==[cid]
    rec=wb._continuous_record(cid)
    assert rec['state']=='running' and retry_id in rec['cursor']['ownedRuns']
    assert list(rec['cursor']['wakeCounts'].values())==[0]


def test_parse_resets_and_fresh_quota_resets_at_spacing(tmp_path):
    from workbench.continuous_recovery import parse_resets
    assert parse_resets({'quota_resets_at':'1795271411'})==1795271411.0
    assert parse_resets({'quota_resets_at':'1795271411000'})==1795271411.0
    assert parse_resets({'quota_resets_at':'in ','ended_at':1000}) is None
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb;cid=run_record(env,eid)
    wb.clock=lambda:10000
    stop(wb,cid,[wb._recovery_block('run:story:create','quota',provider='codex',role='create',resetsAt=10100)])
    assert wb.changed_continuous_runs(10100)==[cid]
    stop(wb,cid,[wb._recovery_block('run:story:create','quota',provider='codex',role='create',resetsAt=10280)])
    assert wb.changed_continuous_runs(10279)==[]
    assert wb.changed_continuous_runs(10280)==[cid]


@pytest.mark.parametrize('recovery', ['manual', 'disconnect', 'episode'])
def test_image_retry_resolves_channel_and_model_at_dispatch(tmp_path, recovery):
    from workbench.images import FakeImageProvider

    env, eid, cid, bid = recoverable_direct_batch(tmp_path)
    wb = env.wb
    old = wb.batch_view(bid)['requests'][0]
    new = FakeImageProvider("alternate", script=["disconnect"])
    new.capabilities["models"] = ["first", "latest"]
    wb.image_providers_map[new.name] = new
    if recovery == 'disconnect':
        assert wb.changed_continuous_runs(old['ended_at'] + 31) == [cid]
    else:
        wb.reconcile_request(old['id'], 'not_executed')
        wb.resubmit_request(old['id'], 'manual-retry')
    wb.save_system_image_channel(new.name, "first")
    if recovery == 'episode':
        wb.save_episode_image_channel(eid, new.name, "first")
    wb.save_system_image_channel(new.name, "latest")
    sent = []
    submit = new.submit
    def capture(req):
        sent.append(req["model"])
        return submit(req)
    new.submit = capture
    wb.execute_batch(bid)
    original, retry = wb.batch_view(bid)['requests']
    assert sent == ["first" if recovery == "episode" else "latest"]
    assert original["id"] == old["id"] and original["provider"] == env.images.name
    assert retry["replaces_id"] == old["id"] and retry["provider"] == new.name
    assert retry["model"] == sent[0] and retry["state"] == "unknown"
    wb.save_system_image_channel(env.images.name)
    new.inspect = lambda rid: ImageOutcome("succeeded", new.completed[rid])
    wb.settle_unknown_requests([bid])
    assert wb.batch_view(bid)["state"] == "completed"
    assert new.sent == 1


def test_repair_of_adopted_image_after_default_model_is_replaced(tmp_path, monkeypatch):
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    channel = env.images
    channel.capabilities['models'] = ['old']
    wb.save_system_image_channel(channel.name, 'old')
    assert wb._image_need_round(cid, wb._need(eid, 'bell')) is None
    original = wb._need(eid, 'bell')['adopted_version_id']
    channel.capabilities['models'] = ['new']
    wb.save_system_image_channel(channel.name, 'new')
    monkeypatch.setattr(wb, '_reviewed_image_prompt', lambda *args: '修正门铃表面')
    review = dict(selected={'bell': original}, actionProtocol=1, decisions={original: dict(action='repair')})
    wb._repair_review_image(cid, eid, review, ('bell', [dict(where='表面', text='修正印迹')]))
    fixed = wb._need(eid, 'bell')['adopted_version_id']
    assert fixed and fixed != original
    batches = wb.episode_batches(eid)
    assert [(b['operation'], b['requests'][0]['model']) for b in batches] == [('generate', 'old'), ('edit', 'new')]
    assert batches[-1]['spec']['items'][0]['inputs'][0] == original


def test_reminder_repair_keeps_visual_references_and_allows_another_expert_repair(tmp_path, monkeypatch):
    from workbench.images import png_bytes
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    assert wb._image_need_round(cid, wb._need(eid, 'bell')) is None
    original = wb._need(eid, 'bell')['adopted_version_id']
    with env.db() as db:
        project = db.execute('SELECT project_id FROM episode WHERE id=?',(eid,)).fetchone()[0]
    cat, kitchen = [wb.register_asset(project,name,png_bytes(16,16,(n,0,0)),'prop',episode_id=eid)['versionId']
                    for name,n in [('猫',10),('厨房',20)]]
    monkeypatch.setattr(wb,'_reviewed_image_prompt',lambda *_:'按实图修比例')
    cards = dict(cat=cat,kitchen=kitchen,bell=original)
    review = dict(selected={'bell':original}, referenceCards=cards, actionProtocol=1, noteCheck='note',
                  decisions={original:dict(action='repair')})
    wb._repair_review_image(cid,eid,review,('bell',[dict(where='画面',text='修比例')]))
    item = wb.episode_batches(eid)[-1]['spec']['items'][0]
    assert item['inputs'][:3] == [original,cat,kitchen]
    assert 'kitchen 为第3张' in item['prompt']
    need = wb._need(eid,'bell')
    fixed = need['adopted_version_id']
    assert fixed != original and not wb._director_adopted(eid,'bell',fixed)
    with env.db() as db:
        db.execute("UPDATE asset_need SET adopted_by=NULL WHERE id=?",(need['id'],))
    assert not wb._director_adopted(eid,'bell',fixed)  # Existing production receipt on upgrade.
    wb.adopt_asset_needs(eid,{'bell':dict(versionId=fixed,revision=need['revision'])},'director-select')
    assert wb._director_adopted(eid,'bell',fixed)  # Director later selects the same version personally.
