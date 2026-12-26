"""Isolated recovery tests for the reviewed full-workflow hardening changes."""
import json
import pytest

from test_continuous_finishing import finishing_fixture
from test_continuous_wake import run_record
from test_image_assess import reply
from test_stress_repairs import fixture as stress_fixture
from workbench.continuous import Halt, UserChange
from workbench.continuous_judgments import fingerprint
from workbench.db import transaction, dumps
from workbench.productionnotes import contains_quote
from workbench.h3rework import _find_unique_shot_span
from workbench.service import Workbench
from workbench.stressrepairs import upstream_basis


def restart(wb):
    return Workbench(wb.store.root,wb.executors,image_providers=wb.image_providers_map)


@pytest.mark.parametrize('text,quote,expected',[
    ('Hello\n  world','Hello world',True),('“猫 门”', '"猫 门"',True),
    ('nowhere','now here',False),('Product 15','Product 1 5',False),
    ('猫 门','猫门',False),('not left','leftward',False),('anything',' ',False),
])
def test_quote_boundaries(text,quote,expected):
    assert contains_quote(text,quote) is expected


def test_unique_span_returns_actual_offsets_and_rejects_ambiguity():
    text='prefix: She holds the “red\n  box”. suffix'
    span=_find_unique_shot_span(text,'She holds the "red box".')
    assert text[slice(*span)]=='She holds the “red\n  box”.'
    assert _find_unique_shot_span('red  box / red\nbox','red box') is None
    assert _find_unique_shot_span('Product 15','Product 1 5') is None
    assert _find_unique_shot_span('The other shot.','red box') is None


def test_h3_whitespace_fallback_changes_only_requested_shot():
    from test_h3rework import ORIGINAL
    from workbench.h3rework import apply_shot_edits
    original=ORIGINAL.replace('The scooter passes.','The scooter\n  passes.')
    result=apply_shot_edits(original,[dict(shot=2,before='The scooter passes.',after='The scooter stops beside the table.')])
    assert result==original.replace('The scooter\n  passes.','The scooter stops beside the table.')
    with pytest.raises(ValueError):
        apply_shot_edits(original,[dict(shot=1,before='The scooter passes.',after='The scooter stops beside the table.')])


@pytest.mark.parametrize('legacy',[False,True])
@pytest.mark.parametrize('switch_model',[False,True])
def test_format_wake_restores_last_failure_and_reuses_success(tmp_path,legacy,switch_model):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb
    def valid(a):return [] if a=={'value':1} else ['value 必须为 1']
    def execute(wb):
        if legacy:return wb._continuous_json(cid,'plan','填写 value',valid)
        return wb._continuous_bounded_json(cid,'格式测试','one','填写 value',{},valid)[0]
    env.codex.script=[reply({'value':8}),reply({'value':9})]
    with pytest.raises(Halt):execute(wb)
    assert wb._continuous_record(cid)['state']=='waiting_external'
    wb=restart(wb)
    before = len(env.codex.calls)
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid,auto=[b['id'] for b in wb._continuous_record(cid)['cursor']['blocks']])
    with pytest.raises(Halt):execute(wb)
    assert len(env.codex.calls) == before
    wb._continuous_update(cid,state='paused')
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid)
    # The director may give the same model one try, including on a legacy decision.
    original = env.codex.calls[-1].model
    env.codex.script=[reply({'value':9}),reply({'value':1})]
    with pytest.raises(Halt):execute(wb)
    assert len(env.codex.calls)==before+1 and env.codex.calls[-1].model==original
    assert 'value 必须为 1' in env.codex.calls[-1].prompt and '"value": 9' in env.codex.calls[-1].prompt
    if switch_model:
        if legacy:
            wb.save_stage_executor(env.art(case['eid'],'plan')['id'],'create','codex','changed-model')
        else:
            wb.save_episode_expert(case['eid'],'codex','changed-model')
    wb._continuous_update(cid,state='paused')
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid)
    assert execute(wb)=={'value':1}
    assert len(env.codex.calls)==before+2 and env.codex.calls[-1].model==('changed-model' if switch_model else original)
    assert 'value 必须为 1' in env.codex.calls[-1].prompt
    assert '"value": 9' in env.codex.calls[-1].prompt
    calls=len(env.codex.calls)
    assert execute(restart(wb))=={'value':1} and len(env.codex.calls)==calls


def test_same_round_restart_uses_saved_run_and_error(tmp_path,monkeypatch):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb
    original=wb._continuous_execute;count=0
    def interrupt(*args,**kwargs):
        nonlocal count
        count+=1
        if count==2:raise RuntimeError('simulated exit before executing correction')
        return original(*args,**kwargs)
    monkeypatch.setattr(wb,'_continuous_execute',interrupt)
    env.codex.script=[reply({'value':9}),reply({'value':1})]
    valid=lambda a:[] if a=={'value':1} else ['value 必须为 1']
    before=len(env.codex.calls)
    with pytest.raises(RuntimeError):wb._continuous_json(cid,'plan','填写 value',valid)
    assert restart(wb)._continuous_json(cid,'plan','填写 value',valid)=={'value':1}
    assert len(env.codex.calls)==before+2 and 'value 必须为 1' in env.codex.calls[-1].prompt


def test_format_auto_wake_uses_existing_three_wake_limit(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb
    env.codex.script=[reply({'value':9})]*8
    def execute():
        with pytest.raises(Halt):
            wb._continuous_json(cid,'plan','填写 value',lambda a:[] if a=={'value':1} else ['value 必须为 1'])
    before = len(env.codex.calls)
    execute();now=wb.clock()
    assert len(env.codex.calls) == before + 2
    assert 'value 必须为 1' in env.codex.calls[-1].prompt
    for i in range(3):
        assert cid in wb.changed_continuous_runs(now+31*(i+1))
        execute()
        assert len(env.codex.calls) == before + 2
    assert cid not in wb.changed_continuous_runs(now+200)
    assert wb._continuous_record(cid)['state']=='failed'
    assert list(wb._continuous_record(cid)['cursor']['wakeCounts'].values())==[3]


def pending_stress(env,eid,rid):
    wb=env.wb;cid=run_record(env,eid)
    with env.db() as db:basis=upstream_basis(db,eid)
    answer=[dict(issueId='I01',waive=True,reason='专家确认可沿用'),dict(issueId='I02',waive=False,optionIndex=0,reason='补齐来源')]
    ident=fingerprint([rid,basis,answer])
    pending=dict(decisionId=ident,reportId=rid,basis=basis,issueIds=['I01','I02'],answer=answer,
                 selected={'I02':0},waived={'I01':'专家确认可沿用'},methods={'I02':'说明钥匙交接'},
                 chooseCandidates=False,stage='script',commandId=f'{cid}:stress-repair:{ident}',planId=None)
    wb._continuous_cursor(cid,pendingStressDecision=pending)
    return cid,pending


def test_partial_waive_then_restart_preserves_original_decision(tmp_path,monkeypatch):
    env,eid,rid=stress_fixture(tmp_path,stage_names=('script','script'));wb=env.wb
    cid,pending=pending_stress(env,eid,rid)
    def crash(*a,**k):raise RuntimeError('exit after waiver, before plan')
    monkeypatch.setattr(wb,'start_repair_plan',crash)
    with pytest.raises(RuntimeError):wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    assert {b['id'] for b in wb.stress_worklist(eid)['blockers'] if b['type']=='issue'}=={'I02'}
    wb=restart(wb);calls=len(env.codex.calls)
    assert wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    assert len(env.codex.calls)==calls  # Creates the original plan, does not ask again.
    plan=wb.stress_worklist(eid)['plans'][0]
    assert [i['id'] for i in plan['issues']]==['I02']
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM ai_decision WHERE continuous_id=? AND kind='waive'",(cid,)).fetchone()[0]==1
    assert len(wb._continuous_record(cid)['cursor']['attempts']['I02'])==1


@pytest.mark.parametrize('state',['open','done','unresolved'])
def test_created_plan_recovers_before_pointer_and_settles_once(tmp_path,monkeypatch,state):
    env,eid,rid=stress_fixture(tmp_path,stage_names=('script','script'));wb=env.wb
    cid,pending=pending_stress(env,eid,rid)
    original=wb.start_repair_plan
    def crash(*a,**k):
        original(*a,**k)
        raise RuntimeError('exit after plan commit, before cursor pointer')
    monkeypatch.setattr(wb,'start_repair_plan',crash)
    with pytest.raises(RuntimeError):wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    plan=wb.stress_worklist(eid)['plans'][0]
    assert wb._continuous_record(cid)['cursor']['pendingStressDecision']['planId'] is None
    # Isolate settlement boundary; real repair execution has separate stage tests.
    with transaction(wb.db_path) as db:db.execute('UPDATE repair_plan SET state=? WHERE id=?',(state,plan['id']))
    wb=restart(wb);resumed=[]
    def finish(cid,pid):
        resumed.append(pid)
        with transaction(wb.db_path) as db:db.execute("UPDATE repair_plan SET state='done' WHERE id=?",(pid,))
        return 'done'
    monkeypatch.setattr(wb,'_continuous_repair',finish)
    assert wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    c=wb._continuous_record(cid)['cursor']
    assert c['rounds']['I02']==1 and c['attempts']['I02'][0]['settled']
    assert c['attempts']['I02'][0]['planId']==plan['id'] and not c['pendingStressDecision']
    assert resumed==([plan['id']] if state=='open' else [])
    assert not wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    assert wb._continuous_record(cid)['cursor']['rounds']['I02']==1


def test_pending_decision_does_not_waive_changed_script(tmp_path):
    env,eid,rid=stress_fixture(tmp_path,stage_names=('script','script'));wb=env.wb
    cid,pending=pending_stress(env,eid,rid)
    old=env.art(eid,'script')['adopted_version_id'];content=wb._continuous_version(old)
    content['scenes'][0]['action']='导演改变了人物动作。'
    env.save_adopt(eid,'script',content,'director-script-change')
    with pytest.raises(UserChange):wb._continuous_checkpoint(cid)
    assert wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    assert not wb._continuous_record(cid)['cursor']['pendingStressDecision']
    with env.db() as db:assert not db.execute("SELECT 1 FROM ai_decision WHERE continuous_id=? AND kind='waive'",(cid,)).fetchone()


def test_legacy_done_plan_settles_without_new_fields(tmp_path):
    env,eid,rid=stress_fixture(tmp_path,stage_names=('script','script'));wb=env.wb
    cid=run_record(env,eid)
    wb._continuous_cursor(cid,attempts={'I02':[dict(round=1,method='说明钥匙交接',result='待复核')]})
    job=wb.start_repair_plan(eid,'report','legacy-plan',rid,{'I02':0})
    with transaction(wb.db_path) as db:db.execute("UPDATE repair_plan SET state='done' WHERE id=?",(job['planId'],))
    assert wb._resume_stress_decision(cid,wb.stress_worklist(eid))
    assert wb._continuous_record(cid)['cursor']['rounds']['I02']==1
    assert not wb._resume_stress_decision(cid,wb.stress_worklist(eid))


@pytest.mark.parametrize('boundary',['before','after'])
def test_stress_ruling_restart_keeps_completed_work(tmp_path,monkeypatch,boundary):
    from test_continuous import repair_fixture
    env,eid,counts=repair_fixture(tmp_path,core=True)
    wb=env.wb
    cid=run_record(env,eid)
    prior=[v['id'] for v in env.art(eid,'world')['versions']]
    rule=wb._stress_final_ruling
    def interrupt(*args,**kwargs):
        if boundary=='after':
            rule(*args,**kwargs)
        raise RuntimeError('interrupted stress ruling')
    monkeypatch.setattr(wb,'_stress_final_ruling',interrupt)
    with pytest.raises(RuntimeError,match='interrupted stress ruling'):
        wb._continuous_stress(cid)
    wb=restart(wb)
    wb._continuous_stress(cid)
    assert counts['selection']==1
    assert not wb._continuous_record(cid)['cursor'].get('pendingStressDecision')
    assert [v['id'] for v in env.art(eid,'world')['versions']]==prior
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM stress_resolution WHERE issue_id='I01' AND disposition='expert_accepted'").fetchone()[0]==1


def test_old_candidate_choice_is_never_dispatched(tmp_path):
    from test_continuous import repair_fixture
    env,eid,_=repair_fixture(tmp_path,core=True)
    prior=env.art(eid,'world')['versions']
    value=env.wb.start_continuous(eid,command_id='old-candidate-choice')
    assert value['state']=='done',value['reason']
    assert env.art(eid,'world')['versions']==prior
    with env.db() as db:
        assert not any(env.wb.store.load_manifest(r[0])[0].get('judgmentKind')=='返修选稿'
                       for r in db.execute('SELECT manifest_relpath FROM run'))


@pytest.mark.parametrize('director',[False,True])
def test_unmatched_role_reference_requires_expert_before_action(tmp_path,monkeypatch,director):
    from test_reference_corrections import fixture
    from workbench import referenceops, imagechoices
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    wb.mark_image(eid,new,'required',requirement=dict(reason='该段服装参考',targetSegments=['G01']))
    if not director:
        with transaction(wb.db_path) as db:
            db.execute("UPDATE required_image_details SET details=json_set(details,'$.selectedBy','agent') WHERE choice_id IN (SELECT id FROM image_choice WHERE asset_version_id=?)",(new,))
    wb.bind_required_image(eid,new,['S03'],vid,'scene','unrelated','另一段参考',wb._continuous_image_rule(eid,new))
    try:wb._continuous_checkpoint(cid)
    except UserChange:pass
    need=dict(need_key='coat',adopted_version_id=new,kind='costume',role_id='owner',scene_ids=[],title='服装参考',description='原服装',state_id='coat',image_prompt='')
    monkeypatch.setattr(wb,'asset_worksheet',lambda eid:dict(rows=[need]))
    events=[]
    def expert(cid,kind,obj,instruction,materials,validate,**kwargs):
        events.append(kind)
        if kind=='素材用途匹配':
            assert materials['images'][0]['candidateShotIds']==[]
            answer=dict(bindings=[dict(needKey='coat',versionId=new,shotIds=[],reason='',unresolvedReason='目标段无人出镜')])
        else:
            assert kind=='未匹配必用图裁决'
            drop=dict(resolutions=[dict(versionId=new,action='drop_requirement',reason='仅解除冲突段要求')])
            assert bool(validate(drop)) is director
            answer=dict(resolutions=[dict(versionId=new,action='revise_plan',segments=['G01'],reason='按导演要求核对本段角色出场')]) if director else drop
        assert not validate(answer)
        return answer,'expert'
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert)
    with pytest.raises(UserChange):wb._continuous_required_bindings(cid)
    assert events==['素材用途匹配','未匹配必用图裁决']
    cursor=wb._continuous_record(cid)['cursor'];repair=cursor['nextRepair']
    assert repair['repairDecision'] and repair['method']=='expert'
    with env.db() as db:
        detail=json.loads(db.execute('SELECT detail FROM ai_decision WHERE id=?',(repair['repairDecision'],)).fetchone()[0])
    assert detail['manuscriptChange'] is director
    assert len(env.art(eid,'plan')['versions'])==1  # No writer has run before expert decision.
    if not director:
        referenceops.apply(wb,cid,vid,repair['repairDecision'])
        with env.db() as db:
            effective=next(r for r in imagechoices.requirements(db,eid,plan) if r['versionId']==new)
        assert effective['shotIds']==['S03']  # Other segment remains required.
        with env.db() as db:
            original=next(r for r in imagechoices.raw_requirements(db,eid) if r['versionId']==new)
        assert 'G01' in original['targetSegments']  # Historical record retained.


def test_owned_prop_remains_eligible_when_owner_is_offscreen(tmp_path,monkeypatch):
    from test_reference_corrections import fixture
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    with env.db() as db:
        db.execute("""UPDATE version SET content=json_insert(content,'$.characters[#]',json(?))
            WHERE id=(SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='characters')""",
            (json.dumps(dict(id="owner",name="船主",identity="船主",goal="到店",behavior="推门",identityRequired=True)),eid))
        db.commit()
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=[dict(id='boat',kind='prop',roleId='owner',description='小船结构',imagePrompt='小船')]),'prop-design')
    wb.mark_image(eid,new,'required',requirement=dict(reason='小船结构',targetSegments=['G01']))
    with transaction(wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=?,decision='reuse' WHERE episode_id=? AND need_key='boat'",(new,eid))
        db.execute("UPDATE required_image_details SET details=json_set(details,'$.selectedBy','agent') WHERE choice_id IN (SELECT id FROM image_choice WHERE asset_version_id=?)",(new,))
    try:wb._continuous_checkpoint(cid)
    except UserChange:pass
    def expert(cid,kind,obj,instruction,materials,validate,**kwargs):
        assert kind=='素材用途匹配'
        assert materials['images'][0]['candidateShotIds']==['S01','S02']
        answer=dict(bindings=[dict(needKey='boat',versionId=new,shotIds=['S01'],reason='本镜可见小船')])
        assert not validate(answer)
        return answer,'expert'
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert)
    wb._continuous_required_bindings(cid)
    assert wb._continuous_image_rule(eid,new)['shotIds']==['S01']
    assert not wb._continuous_record(cid)['cursor'].get('nextRepair')
