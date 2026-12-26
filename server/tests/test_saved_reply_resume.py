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


def test_resume_assembled_draft_with_supporting_cast_without_dispatch(tmp_path, monkeypatch):
    from workbench import roleassembly
    from workbench.materialcontext import binding_context
    env, case, cid, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    inputs = wb._extra_creation_inputs

    def legacy_inputs(db, task):
        records = inputs(db, task)
        by_role = {e["role"]:e for e in records}
        plan = json.loads(by_role["plan_layout"]["text"])
        specs = json.loads(by_role["prompt_scaffold"]["text"])
        spec = specs["G02"]
        windows = [w for w in plan["shots"] if w["segment"] == "G02"]
        for w in windows:
            w["visibleRoles"] = ["porter", "hotel_guest"]
        ref, = spec["refs"]
        ref.update(usage=["identity"], subjectIds=["porter"], shots=[w["id"] for w in windows],
                   sha256=db.execute("SELECT sha256 FROM asset_version WHERE id=?", (ref["assetVersionId"],)).fetchone()[0])
        spec["materialUses"] = [binding_context(ref)]
        spec["assembly"] = roleassembly.scaffold([], spec["refs"], windows)
        for w in spec["assembly"]["windows"]:
            w.pop("visibleRoles")
        by_role["plan_layout"]["text"] = json.dumps(plan)
        by_role["prompt_scaffold"]["text"] = json.dumps(specs)
        return records

    monkeypatch.setattr(wb, "_extra_creation_inputs", legacy_inputs)
    rid = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False,
                         executor={"create":{"provider":"codex"}})["runId"]
    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        if sid == "G02":
            return draft(req, segments="{}")
        return draft(req, segments=json.dumps({sid:dict(txt=segment_text(req,"The dog stops."),sound={})}))
    env.codex.script = [write] * 3
    env.drain(rid)
    path = wb.store.run_dir(rid)/"segment-repair.json"
    receipt = json.loads(path.read_bytes())
    assert receipt["segment"] == "G02"
    raw = dict(draft=dict(summary="At the hotel.",uses=["Hotel porter."],
               events=[dict(action=[dict(role="porter"), " waves to the ", dict(role="hotel_guest"), "."])],
               soundscape="A distant bell."))
    receipt["previousResponse"] = "```json\n"+json.dumps(raw)+"\n```"
    path.write_bytes(canonical(receipt))
    before = len(env.codex.calls)
    result = resume_queue(env, eid, rid, "prompts", monkeypatch, cid)
    assert "The dog stops." in result["segments"]["G01"]["txt"]
    assert "<Subject 1> waves to the hotel guest." in result["segments"]["G02"]["txt"]
    assert len(env.codex.calls) == before and path.read_bytes() == canonical(receipt)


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
    # No explicit permission on wake: the truncated text stays rejected with zero sends.
    from test_continuous_format_switch import claim
    claim(wb, cid, auto=[])
    with pytest.raises(Halt):
        wb._continuous_execute(cid)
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


@pytest.mark.parametrize("kind",["shot","notes","whole","dialogue","located","historical"])
def test_resume_scoped_dialogue_notes_and_edits_once(tmp_path, monkeypatch,kind):
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    from copy import deepcopy
    c=grouped_prompt_case(tmp_path,monkeypatch,paired=kind!="historical")
    wb,env,sid=c.wb,c.env,c.sid
    opts=dict(prompt_segments=[sid],prompt_images=False,base_version_id=c.base,executor={"create":{"provider":"codex"}})
    before=c.initial["content"]["segments"][sid]
    if kind=="notes":
        opts["prompt_notes_only"]=True
        request="只改第二段的备注"
        good=dict(notes="保留草帽。")
    elif kind=="historical":
        request="修改第二段的画面"
        good=before["txt"].replace("The subject moves into frame.","He lifts the hat.",1)
    elif kind in ("shot","dialogue","located"):
        request="只改原拍摄段 seg-05 第2镜"
        if kind!="shot":
            opts.pop("prompt_segments")
            opts.update(auto_dialogue=True,workspace_revision=env.art(c.eid,"prompts")["revision"])
        if kind=="located":
            request="麻烦把 S10 的动作放慢"
        good=dict(edits=[dict(before="He yanks the hat.",after="He lifts the hat.")])
    else:
        request="修改第二段的画面"
        good=dict(draft=deepcopy(before["draft"]))
        good["draft"]["events"][1]["action"]="He lifts the hat."
        good["draft"]["soundscape"]="Only rain."
    env.codex.script=[lambda req: ExecOutcome(True,text="{}")]*2
    if kind=="located":
        env.codex.script.insert(0,lambda req:dict(draft(req,segments=json.dumps([sid])),reply="",directorRequest=request,removedIds=[]))
    rid=wb.create_task(c.eid,"prompts",request,**opts)["runId"]
    env.drain(rid)
    path=wb.store.run_dir(rid)/"segment-repair.json"
    old=json.loads(path.read_bytes())
    receipt=canonical(dict(old,previousResponse=good))
    path.write_bytes(receipt)
    n=len(env.codex.calls)
    recovered=wb.retry_run(rid,command_id="retry-old")
    assert recovered["runId"]==rid
    env.drain(rid)
    with env.db() as db:
        run=db.execute("SELECT * FROM run WHERE id=?",(rid,)).fetchone()
        assert run["status"]=="succeeded",run["diagnostic"]
        assert db.execute("SELECT COUNT(*) FROM run WHERE task_id=?",(run["task_id"],)).fetchone()[0]==1
        (v,)=db.execute("SELECT content FROM version WHERE source_run_id=?",(rid,)).fetchall()
    fields=json.loads(v[0])
    if kind=="notes":
        assert fields==dict(c.initial["content"],notes=good["notes"])
    elif kind=="historical":
        assert fields["segments"][sid]["txt"]==good!=before["txt"]
    else:
        assert fields["segments"][sid]["txt"]==before["txt"].replace("He yanks the hat.","He lifts the hat.")
    assert wb.retry_run(rid,command_id="retry-old")==recovered
    assert len(env.codex.calls)==n and path.read_bytes()==receipt


def test_scoped_retry_keeps_base_and_source_window(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case,edit_response
    c=grouped_prompt_case(tmp_path,monkeypatch)
    calls=[]
    wrong=edit_response(calls,"The dog taps key 9.","He touches key 9.")
    right=edit_response(calls,"He yanks the hat.","He lifts the hat.")
    c.env.codex.script=[wrong,wrong]
    job=c.wb.create_task(c.eid,"prompts","参考原拍摄段 seg-06，只改原拍摄段 seg-05 第2镜",
                         base_version_id=c.base,prompt_images=False,executor={"create":{"provider":"codex"}})
    rid=job["runId"]
    c.env.drain(rid)
    assert len(calls)==2 and c.env.art(c.eid,"prompts")["versions"][-1]["id"]==c.base
    c.env.codex.script=[wrong]
    retry=c.wb.retry_run(rid,command_id="resume-wrong")
    c.env.drain(retry["runId"])
    assert c.wb.retry_run(rid,command_id="resume-wrong")==retry and len(calls)==3
    assert c.env.art(c.eid,"prompts")["versions"][-1]["id"]==c.base
    c.env.codex.script=[right]
    new=c.wb.retry_run(retry["runId"],command_id="resume-right")
    c.env.drain(new["runId"])
    assert len(calls)==4
    v=c.env.art(c.eid,"prompts")["versions"][-1]
    assert v["base_id"]==c.base and v["source_run_id"]==new["runId"]
    assert all("交 edits 数组" in r.prompt for r in calls)
    assert v["content"]["segments"][c.sid]["txt"]==c.initial["content"]["segments"][c.sid]["txt"].replace(
        "He yanks the hat.","He lifts the hat.")


def test_replay_does_not_swap_uses_twice(tmp_path,monkeypatch):
    from test_roleassembly import manually_ordered_case
    from workbench.executors.base import ExecOutcome
    from copy import deepcopy
    c=manually_ordered_case(tmp_path,monkeypatch)
    entry=c.wb._continuous_version(c.ordered)["segments"][c.sid]
    c.env.codex.script=[lambda req:ExecOutcome(True,text="{}")]*2
    rid=c.wb.create_task(c.eid,"prompts","改第二段",base_version_id=c.ordered,prompt_images=True,
                         executor={"create":{"provider":"codex"}})["runId"]
    c.env.drain(rid)
    path=c.wb.store.run_dir(rid)/"segment-repair.json"
    raw=deepcopy(entry["draft"])
    raw["events"][1]["action"]="He raises his hat."
    raw["uses"][-2:]=["The library layout.","A blue cup handle."]
    path.write_bytes(canonical(dict(json.loads(path.read_bytes()),previousResponse=dict(draft=raw))))
    n=len(c.env.codex.calls)
    assert c.wb.retry_run(rid,command_id="reuse-draft")["runId"]==rid
    c.env.drain(rid)
    final=c.env.art(c.eid,"prompts")["versions"][-1]
    assert final["source_run_id"]==rid and len(c.env.codex.calls)==n
    new=final["content"]["segments"][c.sid]
    assert new["txt"]==entry["txt"].replace("He yanks the hat.","He raises his hat.")
    assert new["refs"]==entry["refs"] and new["draft"]["uses"]==entry["draft"]["uses"]
    assert json.loads(path.read_bytes())["previousResponse"]==dict(draft=raw)


def test_unknown_receipt_never_redispatches(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    from workbench.errors import Conflict
    from workbench import savedreply
    c=grouped_prompt_case(tmp_path,monkeypatch)
    receipt=canonical(dict(state="submitted",provider="api:compatible",clientRequestId="pending",status=200))
    def unknown(req):
        (req.workdir/"api-dispatch-1.json").write_bytes(receipt)
        return ExecOutcome(False,error_class="submission_unknown",diagnostic="已受理")
    n=len(c.env.codex.calls)
    c.env.codex.script=[unknown]
    rid=c.wb.create_task(c.eid,"prompts","改第二段第2镜",base_version_id=c.base,prompt_images=False,
                         executor={"create":{"provider":"codex"}})["runId"]
    c.env.drain(rid)
    for i in range(2):
        with transaction(c.wb.db_path) as db:
            assert not savedreply.queue(c.wb,db,rid,segmented=True)
        with pytest.raises(Conflict):
            c.wb.retry_run(rid,command_id="unknown-"+str(i))
    marker,=c.wb.store.run_dir(rid).rglob("api-dispatch-*.json")
    assert marker.read_bytes()==receipt and len(c.env.codex.calls)==n+1
    assert c.env.art(c.eid,"prompts")["versions"]==[c.initial]


@pytest.mark.parametrize("kind",["events","edits","notes","text"])
def test_complete_wrapped_reply_is_collected_locally_once(tmp_path,monkeypatch,kind):
    from copy import deepcopy
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    c=grouped_prompt_case(tmp_path,monkeypatch,paired=kind!="text")
    before=c.initial["content"]["segments"][c.sid]
    change="He lifts the hat."
    request="修改第二段的画面"
    expected=before["txt"].replace("He yanks the hat.",change)
    if kind=="events":
        body=dict(draft=deepcopy(before["draft"]))
        body["draft"]["events"][1]["action"]=change
    elif kind=="edits":
        request="只改第二段第2镜"
        body=dict(edits=[dict(before="He yanks the hat.",after=change)])
    elif kind=="notes":
        request="只改第二段的备注"
        body=dict(notes="保留草帽。")
    else:
        expected=before["txt"].replace("The subject moves into frame.",change,1)
        body=dict(txt=expected)
    raw=canonical(dict(result=dict(fields=body)))
    received=[]
    def complete(req):
        path=req.workdir.parent / f"raw-response-{req.attempt}.txt"
        path.write_bytes(raw)
        received.append(path)
        return ExecOutcome(False,error_class="schema",diagnostic="outer envelope")
    n=len(c.env.codex.calls)
    saved=c.submit(request,base=c.base,responses=[complete,complete],images=kind!="notes",
                   prompt_notes_only=kind=="notes",prompt_segments=[c.sid])
    assert len(received)==1 and received[0].read_bytes()==raw
    assert len(c.env.codex.calls)==n+1 and len(c.env.art(c.eid,"prompts")["versions"])==2
    if kind=="notes":
        assert saved["content"]==dict(c.initial["content"],**body)
    else:
        assert saved["content"]["segments"][c.sid]["txt"]==expected!=before["txt"]
        assert saved["content"]["segments"][c.ids[0]]==c.initial["content"]["segments"][c.ids[0]]


def test_manual_action_wins_over_late_reply_and_survives_retry(tmp_path,monkeypatch):
    from copy import deepcopy
    from test_video_groups import grouped_prompt_case,edit_response
    from workbench import savedreply
    from workbench.executors.base import ExecOutcome
    c=grouped_prompt_case(tmp_path,monkeypatch)
    wb,env=c.wb,c.env
    opts=dict(prompt_images=False,executor={"create":{"provider":"codex"}})
    env.codex.script=[lambda req:ExecOutcome(True,text="{}")]*2
    late=wb.create_task(c.eid,"prompts","只改第二段第2镜",base_version_id=c.base,**opts)["runId"]
    env.drain(late)
    path=wb.store.run_dir(late)/"segment-repair.json"
    original=json.loads(path.read_bytes())
    receipt=canonical(dict(original,previousResponse=dict(edits=[
        dict(before="He yanks the hat.",after="He tosses the hat.")])))
    path.write_bytes(receipt)
    aid=env.art(c.eid,"prompts")["id"]
    body=deepcopy(c.initial["content"])
    old=body["segments"][c.sid]["txt"]
    manual=old.replace("He yanks the hat.","He gently lifts the hat.")
    body["segments"][c.sid]["txt"]=manual
    chosen=wb.save_manual(aid,c.base,body,"director-manual")["versionId"]
    wb.adopt(aid,chosen,None,"director-choice",and_continue=True)
    count=len(env.codex.calls)
    with env.db() as db:
        assert not savedreply.queue(wb,db,late,segmented=True)
    assert not wb.restart_continuous_runs()
    assert len(env.codex.calls)==count and path.read_bytes()==receipt
    assert env.art(c.eid,"prompts")["adopted_version_id"]==chosen
    assert wb._continuous_version(c.base)["segments"][c.sid]["txt"]==old
    calls=[]
    def notes(req):
        calls.append(req)
        return ExecOutcome(True,text="只保留导演确认的动作。")
    noted=c.submit("只改第二段的备注",base=chosen,responses=[notes])
    assert noted["content"]==dict(body,notes="只保留导演确认的动作。")
    env.codex.script=[lambda req:calls.append(req) or ExecOutcome(False,error_class="timeout")]
    job=wb.create_task(c.eid,"prompts","只改第二段第1镜",base_version_id=noted["id"],**opts)
    env.drain(job["runId"])
    env.codex.script=[edit_response(calls,"The dog taps key 9.","He checks the keys.")]
    resumed=wb.retry_run(job["runId"],command_id="resume-adjacent")
    env.drain(resumed["runId"])
    final=env.art(c.eid,"prompts")
    v=next(v for v in final["versions"] if v["source_run_id"]==resumed["runId"])
    assert final["adopted_version_id"]==chosen and len(calls)==3
    assert v["content"]["segments"][c.sid]["txt"]==manual.replace("The dog taps key 9.","He checks the keys.")
    assert v["content"]["segments"][c.ids[0]]==body["segments"][c.ids[0]]
    for req in calls:
        assert "He yanks the hat." not in req.prompt and "He tosses the hat." not in req.prompt
        assert req.prompt.count("He gently lifts the hat.")==1


@pytest.mark.parametrize("fault",["missing-event","wrong-image","other-window","ambiguous"])
def test_receipt_with_content_error_needs_only_the_failed_unit(tmp_path,monkeypatch,fault):
    from copy import deepcopy
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    c=grouped_prompt_case(tmp_path,monkeypatch)
    prior=c.initial["content"]["segments"][c.sid]
    after="He holds his hat."
    request="只改第二段第2镜"
    fix=dict(edits=[dict(before="He yanks the hat.",after=after)])
    if fault in ("missing-event","wrong-image"):
        request="修改第二段的画面"
        fix=dict(draft=deepcopy(prior["draft"]))
        fix["draft"]["events"][1]["action"]=after
        bad=deepcopy(fix)
        if fault=="missing-event":
            bad["draft"]["events"].pop()
        else:
            bad["refs"]=[dict(prior["refs"][0],assetVersionId="unrelated-image")]
    elif fault=="other-window":
        bad=dict(edits=[dict(before="The dog taps key 9.",after=after)])
    else:
        bad='{"edits":[],"edits":'+json.dumps(fix["edits"])+'}'
    c.env.codex.script=[lambda req:ExecOutcome(True,text="{}")]*2
    job=c.wb.create_task(c.eid,"prompts",request,base_version_id=c.base,prompt_images=True,
                         prompt_segments=[c.sid],executor={"create":{"provider":"codex"}})
    rid=job["runId"]
    c.env.drain(rid)
    path=c.wb.store.run_dir(rid)/"segment-repair.json"
    receipt=canonical(dict(json.loads(path.read_bytes()),previousResponse=bad,formatOnly=True))
    path.write_bytes(receipt)
    hits=[]
    def correct(req):
        hits.append(req)
        return ExecOutcome(True,text=json.dumps(fix))
    c.env.codex.script=[correct,correct]
    n=len(c.env.codex.calls)
    resumed=c.wb.retry_run(rid,command_id="request-authorized-repair")
    assert resumed["runId"]!=rid
    c.env.drain(resumed["runId"])
    assert len(hits)==1 and len(c.env.codex.calls)==n+1 and hits[0].images
    assert path.read_bytes()==receipt
    art=c.env.art(c.eid,"prompts")
    assert len(art["versions"])==2
    new=art["versions"][-1]["content"]["segments"]
    assert new[c.sid]["txt"]==prior["txt"].replace("He yanks the hat.",after)
    assert new[c.sid]["refs"]==prior["refs"] and new[c.ids[0]]==c.initial["content"]["segments"][c.ids[0]]
