"""Resume through the public command, stopping at queue completion before expert adoption."""
import json
import pytest

from test_continuous_wake import run_record
from test_planwriting import make_shooting_episode
from test_continuous_finishing import finishing_fixture
from test_segmentwriting import segment_text
from workbench.continuous import Halt
from workbench.executors.fake import draft, sections
from workbench.db import transaction
from workbench.storage import canonical


def resume_queue(env,eid,rid,stage,monkeypatch,cid=None):
    wb=env.wb
    cid=cid or run_record(env,eid,stage=stage)
    with env.db() as db:
        stamp=wb._continuous_user_stamp(db,eid,[rid])
    wb._continuous_cursor(cid,queue=[rid],ownedRuns=[rid],runId=rid,progressStage=stage,phase='draft',userStamp=stamp)
    wb._continuous_update(cid,state='failed',reason='原任务已补正一次，仍未通过：旧校验')
    monkeypatch.setattr(wb,'_advance_continuous',wb._continuous_execute)
    wb.resume_continuous(cid,command_id='resume-'+rid)
    assert not wb._continuous_record(cid)['cursor']['queue']
    with env.db() as db:
        r=db.execute("SELECT * FROM run WHERE id=?",(rid,)).fetchone()
        assert r['status']=='succeeded',r['diagnostic']
        assert db.execute('SELECT count(*) FROM run WHERE task_id=?',(r['task_id'],)).fetchone()[0]==1
        v,=db.execute('SELECT content FROM version WHERE source_run_id=?',(rid,))
    env.drain(rid)
    return json.loads(v[0])


def test_e56_recheck_before_exhaustion(tmp_path,monkeypatch):
    env,pid,eid=make_shooting_episode(tmp_path,[dict(id='SEG01',order=1,sceneId='S01',duration_ms=5000,action='进门')],initial_assets=False)
    wb=env.wb
    wb.set_optional_stage(eid,'stress',True,'验证恢复')
    wb.open_stage(eid,'asset_design')
    original=env.image(pid,eid,'玄关','scene')['versionId']
    with env.db() as db:
        db.execute("INSERT INTO library_entry(id,project_id,asset_version_id,usage,status,created_at) VALUES(?,?,?,?,?,?)",
                   ('hall-original',pid,original,'milo-home-hallway@v1 · 玄关','approved',0))
    rid=wb.create_task(eid,'asset_design','按采用稿整理素材清单',command_id='e56')['runId']
    directory=wb.store.run_dir(rid)
    for n in (1,2):
        doc=dict(strategy='lightweight',notes='原稿'+str(n),assets=[
            dict(id='hallway-scene',kind='scene',description='复用 milo-home-hallway@v1；玄关亮地砖与通向内部的短走廊。',
                 libraryEntryId='mistyped',sceneIds=['S01'],evidenceStatus='candidate',dependsOn=[]),
            dict(id='bed',kind='prop',roleId='milo',stateId='default',description='小窝垫',imagePrompt='灰色小窝垫'),
            dict(id='shoes',kind='prop',roleId='milo',stateId='default',description='鞋',imagePrompt='湿鞋')])
        (directory/f'raw-response-{n}.txt').write_bytes(canonical(doc))
    with transaction(wb.db_path) as db:
        wb._finish(rid,'failed',reason='回包两次不符合契约',diagnostic='hallway-scene 须引用本项目已核准、类别对应的复用库编号',attempts=1,db=db)
        db.execute("UPDATE run SET executor_version='original-version',session_id='original-session' WHERE id=?",(rid,))
    result=resume_queue(env,eid,rid,'asset_design',monkeypatch)
    assert result['notes']=='原稿2' and result['assets'][0]['libraryEntryId']=='hall-original'
    assert not env.codex.calls and env.images.sent==0
    with env.db() as db:
        assert tuple(db.execute("SELECT format_attempts,executor_version,session_id FROM run WHERE id=?",(rid,)).fetchone())==(1,'original-version','original-session')
    assert not env.art(eid,'asset_design')['adopted_version_id']


def test_e49_recheck_only_failed_segment(tmp_path,monkeypatch):
    env,case,cid,_=finishing_fixture(tmp_path,through_plan=True)
    wb,eid=env.wb,case['eid']
    job=wb.create_task(eid,'prompts','逐段起草',prompt_images=False,executor={'create':{'provider':'codex'}})
    rid=job['runId']
    saved=[]
    def write(req):
        sid,=json.loads(sections(req.prompt)['prompt_scaffold'])
        entry=dict(txt=segment_text(req,'The dog steps forward.'),sound={})
        if sid=='G02':
            saved.append(draft(req,segments=json.dumps({sid:[entry]})))
            return draft(req,segments='{}')
        return draft(req,segments=json.dumps({sid:entry}))
    env.codex.script=[write,write,write]
    env.drain(rid)
    path=wb.store.run_dir(rid)/'segment-repair.json'
    receipt=json.loads(path.read_bytes())
    assert receipt['segment']=='G02'
    path.write_bytes(canonical(dict(receipt,previousResponse=saved[-1])))
    before=len(env.codex.calls)
    result=resume_queue(env,eid,rid,'prompts',monkeypatch,cid)
    assert set(result['segments'])=={'G01','G02'}
    assert len(env.codex.calls)==before


def test_board_recheck_keeps_completed_batch(tmp_path,monkeypatch):
    from test_batch1_precision_efficiency import _two_shots
    specs=[dict(id=sid,order=i,sceneId='S01',duration_ms=5000,action='进门') for i,sid in enumerate(('SEG01','SEG02'),1)]
    env,_,eid=make_shooting_episode(tmp_path,specs)
    wb=env.wb
    rid=wb.create_task(eid,'plan','逐段起草')['runId']
    saved=[]
    def write(req):
        sid=json.loads(sections(req.prompt)['plan_batch'])['segments'][0]['id']
        result=draft(req,segments=json.dumps([dict(id=sid,strategy='flex',purpose='进门')]),
                     shots=json.dumps(_two_shots(sid,'进门')))
        if sid=='SEG02':
            saved.append(result)
            return draft(req,segments='[]',shots='[]')
        return result
    env.codex.script=[write,write,write]
    env.drain(rid)
    path=wb.store.run_dir(rid)/'segment-repair.json'
    receipt=json.loads(path.read_bytes())
    assert receipt['segment']=='SEG02'
    path.write_bytes(canonical(dict(receipt,previousResponse=saved[-1])))
    before=len(env.codex.calls)
    result=resume_queue(env,eid,rid,'plan',monkeypatch)
    assert [r['id'] for r in result['segments']]==['SEG01','SEG02']
    assert len(env.codex.calls)==before


def test_unusable_old_reply_stays_failed_without_new_dispatch(tmp_path,monkeypatch):
    from test_continuous_format_switch import make_run
    env,eid,cid,rid=make_run(tmp_path)
    wb=env.wb
    (wb.store.run_dir(rid)/'raw-response-2.txt').write_text('{"synopsis":')
    with transaction(wb.db_path) as db:
        wb._finish(rid,'failed',reason='回包两次不符合契约',diagnostic='正文截断',attempts=1,db=db)
    with pytest.raises(Halt):
        resume_queue(env,eid,rid,'story',monkeypatch,cid)
    assert not env.codex.calls and not env.ag.calls
    assert not env.art(eid,'story')['versions']
    assert wb._continuous_record(cid)['state']=='failed'


@pytest.mark.parametrize('failures',[1,2])
def test_local_ingestion_self_recovers_without_rewriting(tmp_path,monkeypatch,failures):
    from test_continuous_format_switch import make_run
    env,eid,cid,rid=make_run(tmp_path)
    wb=env.wb
    original=wb._ingest
    calls=[]
    def intermittent(*args,**kwargs):
        calls.append(args[0])
        if len(calls)<=failures:
            raise RuntimeError('temporary local store fault')
        return original(*args,**kwargs)
    monkeypatch.setattr(wb,'_ingest',intermittent)
    if failures==2:
        with pytest.raises(Halt):
            wb._continuous_execute(cid)
        assert wb._continuous_record(cid)['state']=='waiting_external'
        assert wb.changed_continuous_runs(now=wb.clock()+90)==[cid]
    wb._continuous_execute(cid)
    assert calls==[rid]*(failures+1)
    assert len(env.codex.calls)==1 and not env.ag.calls
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM version WHERE source_run_id=?',(rid,)).fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM run WHERE task_id=(SELECT task_id FROM run WHERE id=?)',(rid,)).fetchone()[0]==1
    assert not wb._continuous_record(cid)['cursor']['queue']


def test_saved_script_review_uses_script_contract(tmp_path):
    from types import SimpleNamespace
    from workbench import savedreply
    run=dict(id='run',purpose='review',target_version_id='script-3',input_hash='original')
    raw=dict(decision='pass',observations=[dict(evidence='本场动作连续')],issues=[])
    (tmp_path/'raw-response-1.txt').write_bytes(canonical(raw))
    def precheck(r,t,kind,result):
        assert kind=='review' and result['pass']=='script'
        assert result['reviewedVersionId']=='script-3'
        return []
    wb=SimpleNamespace(store=SimpleNamespace(run_dir=lambda _:tmp_path),_precheck=precheck)
    assert savedreply.whole(wb,run,dict(stage='script'),{})['kind']=='review'


def test_pause_prevents_local_recovery_dispatch(tmp_path):
    from test_continuous_format_switch import make_run, fail
    env,eid,cid,rid=make_run(tmp_path)
    wb=env.wb
    fail(wb,rid,'回包无法入库')
    with pytest.raises(Halt):
        wb._continuous_execute(cid)
    wb.pause_continuous(cid)
    assert wb.changed_continuous_runs(now=wb.clock()+600)==[]
    assert wb._continuous_record(cid)['state']=='paused'
    assert not env.codex.calls and not env.ag.calls


def test_scoped_segment_extracts_only_the_named_body():
    from workbench.segmentwriting import segment_map
    selected = dict(txt='The dog glances aside.')
    assert segment_map({'G01':dict(txt='Unrelated'), 'G07':selected},'G07') == {'G07':selected}
    for bad in ({'G07':dict(id='G01',txt='Wrong'), 'G01':selected},
                {'G07':selected, ' G07 ':selected}, {'G01':selected}):
        with pytest.raises(ValueError):
            segment_map(bad,'G07')


@pytest.mark.parametrize('bounded',[False,True])
def test_discussion_ingest_recovers_without_release_or_redispatch(tmp_path,monkeypatch,bounded):
    from test_image_assess import reply
    env,case,cid,_ = finishing_fixture(tmp_path)
    wb,eid = env.wb,case['eid']
    art = env.art(eid,'plan')
    options = dict(bounded_judgment=dict(kind='采用决定',materials={'value':1})) if bounded else {}
    job = wb.create_task(eid,'plan','只核对当前稿',discussion_only=True,
                         workspace_revision=art['revision'],executor=dict(create=dict(provider='codex')),**options)
    rid = job['runId']
    env.codex.script = [reply(dict(value=1))]
    before = len(env.codex.calls),len(env.ag.calls)
    original = wb._ingest
    calls = []
    def intermittent(run_id,kind,outcome,attempts,dialogue=None):
        calls.append((run_id,kind,dialogue))
        if len(calls)==1:
            raise RuntimeError('temporary local save failure')
        return original(run_id,kind,outcome,attempts,dialogue)
    monkeypatch.setattr(wb,'_ingest',intermittent)
    wb._continuous_execute(cid,rid)
    assert len(calls)==2 and calls[0]==calls[1]
    assert calls[0][0:2]==(rid,'discussion') and calls[0][2]['readOnly']
    assert (len(env.codex.calls),len(env.ag.calls))==(before[0]+1,before[1])
    assert not wb._continuous_record(cid)['cursor']['queue']
    current=env.art(eid,'plan')
    assert current['adopted_version_id']==art['adopted_version_id']
    assert len(current['versions'])==len(art['versions'])
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone()[0]=='succeeded'
        assert not db.execute("SELECT 1 FROM ai_decision WHERE json_extract(detail,'$.failedRun')=?",(rid,)).fetchone()
