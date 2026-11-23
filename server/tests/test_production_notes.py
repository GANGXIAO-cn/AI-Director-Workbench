"""PN-T1–T5: deterministic versioned assignments and candidate coverage."""
from workbench import productionnotes as pn


def basis():
    return dict(reportVersionId='report-new',notes=[dict(id='P01',note='保留门厅位置'),dict(id='P02',note='镜头中显示支撑关系')],stages={s:{} for s in pn.STAGES})


def response(key,owner,status='applied',**extra):
    return dict(id=key,reportVersionId='report-new',owner=owner,status=status,**extra)


def test_PN_T1_asset_design_must_respond_to_all_notes():
    content=dict(assets=[dict(id='room')],productionNoteResponses=[response('P01','asset_design',where='room')])
    errors=pn.check('asset_design',content,basis())
    assert errors==['制作提醒 P02 尚未回应（负责阶段：asset_design）']
    content['productionNoteResponses'].append(response('P02','plan','assigned',reason='镜头负责呈现支撑'))
    assert pn.check('asset_design',content,basis())==[]


def test_PN_T2_applied_location_must_exist_in_candidate():
    content=dict(assets=[dict(id='room')],productionNoteResponses=[response('P01','asset_design',where='missing'),response('P02','plan','assigned',reason='镜头负责')])
    assert any('where' in error for error in pn.check('asset_design',content,basis()))
    content['productionNoteResponses'][0].pop('where')
    content['productionNoteResponses'][0]['whereIds']=['room','old-room']
    assert not pn.check('asset_design',content,basis())


def test_PN_T3_asset_and_plan_applied_cover_final_candidate():
    b=basis();b['stages']['asset_design']=dict(assets=[dict(id='room')],productionNoteResponses=[response('P01','asset_design',where='room'),response('P02','plan','assigned',reason='镜头负责')])
    plan=dict(shots=[dict(id='S01')],productionNoteResponses=[response('P02','plan',where='S01')])
    assert not pn.check('plan',plan,b)
    b['stages']['plan']=plan
    assert not pn.check('prompts',dict(segments={'G01':{}}),b,coverage=True)


def test_PN_T4_unapplied_assignment_blocks_candidate_not_old_prompt():
    b=basis();b['notes']=[dict(id='P03',note='需要显示道具')]
    b['stages']['asset_design']=dict(productionNoteResponses=[response('P03','prompts','assigned',reason='最后落实')])
    b['stages']['prompts']=dict(segments={'G01':{}},productionNoteResponses=[response('P03','prompts',where='G01')])
    errors=pn.check('prompts',dict(segments={'G01':{}}),b,coverage=True)
    assert '制作提醒 P03 尚未落实（负责阶段：prompts）' in errors
    assert not pn.check('prompts',b['stages']['prompts'],b,coverage=True)


def test_PN_T5_old_report_responses_do_not_count_after_new_adoption():
    b=basis();old=[dict(response(key,'asset_design',where='room'),reportVersionId='report-old') for key in ('P01','P02')]
    b['stages']['asset_design']=dict(assets=[dict(id='room')],productionNoteResponses=old)
    errors=pn.check('asset_design',b['stages']['asset_design'],b)
    assert len([e for e in errors if '当前06' in e])==2
    assert len([e for e in pn.check('prompts',dict(segments={}),b,coverage=True) if '尚未落实' in e])==2


def test_PN_T1_continuous_adoption_rejects_missing_note_response(tmp_path):
    from test_image_assess import fixture
    env,eid,_=fixture(tmp_path)
    old=env.art(eid,'asset_design')['adopted_version_id']
    env.save_adopt(eid,'stress',dict(retelling='门铃在门厅',scope='本集',diagnosis='故事成立',issues=[],options=[],productionNotes=[dict(id='P01',note='保持门厅位置',sceneIds=['场01'])]),'report')
    result=env.wb.start_continuous(eid,target_stage='delivery',command_id='start')
    # Exercise the adoption boundary directly; the legacy fixture deliberately
    # skips stress, so its preceding orchestration is not part of this scenario.
    from workbench.continuous import UserChange
    import pytest
    env.wb._continuous_update(result['id'],state='running')
    with pytest.raises(UserChange):env.wb._continuous_adopt(result['id'],'asset_design',old)
    assert 'P01' in env.wb._continuous_record(result['id'])['reason']
    assert env.wb._continuous_record(result['id'])['cursor']['nextRepair']['stage']=='asset_design'
    assert env.art(eid,'asset_design')['adopted_version_id']==old
    job=env.wb.create_task(eid,'asset_design','核对提醒输入',discussion_only=True,workspace_revision=env.art(eid,'asset_design')['revision'])
    manifest=env.wb.run_manifest(job['runId'])['manifest']
    assert any(entry['role']=='production_note_assignments' for entry in manifest['inputs'])


def test_unchanged_notes_reuse_prior_report_responses(tmp_path):
    from test_image_assess import fixture
    env,eid,_=fixture(tmp_path)
    report=dict(retelling='门铃在门厅',scope='本集',diagnosis='原诊断',issues=[],options=[],productionNotes=[dict(id='P01',note='保持门厅位置',sceneIds=['场01'])])
    old,_=env.save_adopt(eid,'stress',report,'note-original')
    new,_=env.save_adopt(eid,'stress',dict(report,diagnosis='仅同步诊断'),'note-same')
    with env.db() as db:b=pn.context(db,eid)
    assert old in b['reportVersionIds'] and new in b['reportVersionIds']
    content=dict(assets=[dict(id='room')],productionNoteResponses=[dict(id='P01',reportVersionId=old,owner='asset_design',status='applied',whereIds=['room'])])
    assert not pn.check('asset_design',content,b)
    env.save_adopt(eid,'stress',dict(report,productionNotes=[dict(id='P01',note='改到屋顶',sceneIds=['场01'])]),'note-changed')
    with env.db() as db:b=pn.context(db,eid)
    assert old not in b['reportVersionIds']
    assert pn.check('asset_design',content,b)


def test_model_projection_keeps_evidence_and_does_not_change_frozen_inputs():
    import copy
    import json
    from workbench.prompts import prompt_from
    from workbench.executors.fake import sections
    response_record=response('P01','asset_design',whereIds=['room'],reason='保持门厅位置')
    content=dict(productionNoteResponses=[response_record],notes='已移除 reportVersionId；门厅位置不改。')
    entries=[dict(role='base_version',name='base.json',text=json.dumps(content)),
             dict(role='judgment_materials',name='判断.json',text=json.dumps(dict(before=content,after=content))),
             dict(role='production_note_assignments',name='分工.json',text=json.dumps(dict(
                 reportVersionId='report-new',reportVersionIds=['report-old'],notes=basis()['notes'],assignments=[response_record]))),
             dict(role='request',name='request.txt',text='上轮要求删除 reportVersionId，保留其余内容。')]
    original=copy.deepcopy(entries)
    for purpose in ('create','revise','review','bounded_judgment'):
        prompt=prompt_from(entries,'交回本次结果',purpose)
        parsed=sections(prompt)
        assert pn.MODEL_BOUNDARY in prompt
        assert json.loads(parsed['base_version'])==pn.model_value(content)
        assert json.loads(parsed['judgment_materials'])==pn.model_value(dict(before=content,after=content))
        assignments=json.loads(parsed['production_note_assignments'])
        assert 'reportVersionId' not in assignments and 'reportVersionIds' not in assignments
        assert assignments['assignments'][0]=={k:v for k,v in response_record.items() if k!='reportVersionId'}
        assert parsed['request'].strip()=='上轮要求删除 reportVersionId，保留其余内容。'
        assert 'report-new' not in prompt and 'report-old' not in prompt
    assert entries==original


def test_writer_roundtrip_restores_internal_binding_but_expert_cannot_see_it(tmp_path):
    import json
    from test_image_assess import fixture
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.executors.fake import draft, sections
    env,eid,_=fixture(tmp_path);wb=env.wb
    report_id,_=env.save_adopt(eid,'stress',dict(retelling='门铃在门厅',scope='本集',diagnosis='故事成立',
        issues=[],options=[],productionNotes=[dict(id='P01',note='保持门厅位置',sceneIds=['场01'])]),'report')
    record=dict(id='P01',owner='asset_design',status='applied',whereIds=['bell'],reason='保持门厅位置')
    def write(req):
        assignments=json.loads(sections(req.prompt)['production_note_assignments'])
        assert 'reportVersionId' not in assignments
        return draft(req,productionNoteResponses=json.dumps([record]),notes='已移除 reportVersionId，其余内容不改。')
    env.codex.script=[write]
    job=wb.create_task(eid,'asset_design','修正制作提醒回应',command_id='note-projection-write')
    env.drain(job['runId'])
    with env.db() as db:
        row_=db.execute('SELECT id,content FROM version WHERE source_run_id=?',(job['runId'],)).fetchone()
        assert row_ is not None
        content=json.loads(row_['content'])
        assert content['productionNoteResponses']==[dict(record,reportVersionId=report_id)]
        assert not pn.check('asset_design',content,pn.context(db,eid))
    manifest=wb.run_manifest(job['runId'])['manifest']
    source=next(e for e in manifest['inputs'] if e['role']=='production_note_assignments')
    assert json.loads(wb.store.read_blob(source['sha256']))['reportVersionId']==report_id
    seen=[]
    def judge(req):
        materials=json.loads(sections(req.prompt)['judgment_materials'])
        assert materials['content']['productionNoteResponses']==[record]
        assert pn.MODEL_BOUNDARY in req.prompt
        seen.append(materials)
        return discussion(req,action='adopt',reason='实际落实内容完整，系统内部关联不属于返修事项。')
    env.codex.script=[judge]
    cid=run_record(env,eid)
    version=next(v for v in env.art(eid,'asset_design')['versions'] if v['id']==row_['id'])
    wb._stage_ruling(cid,'asset_design',version,dict(blocking=[]))
    assert len(seen)==1
    with env.db() as db:
        saved=json.loads(db.execute('SELECT content FROM version WHERE id=?',(row_['id'],)).fetchone()[0])
    assert saved==content


def test_late_recheck_projects_prose_embedded_materials(tmp_path,monkeypatch):
    import json
    from test_image_assess import fixture
    from test_continuous_wake import run_record
    from workbench.db import transaction
    env,eid,_=fixture(tmp_path);wb=env.wb
    cid=run_record(env,eid)
    art=env.art(eid,'asset_design');vid=art['adopted_version_id']
    original=wb._continuous_version(vid)
    content=dict(original,productionNoteResponses=[dict(id='P01',reportVersionId='private-report-binding',
        owner='asset_design',status='applied',whereIds=['bell'],reason='保持门厅位置')])
    monkeypatch.setattr(wb,'_continuous_version',lambda _:content)
    monkeypatch.setattr(wb,'_fix_context',lambda _:dict(adopted=dict(asset_design=dict(versionId=vid,content=content))))
    with transaction(wb.db_path) as db:
        pid=db.execute('SELECT project_id FROM episode WHERE id=?',(eid,)).fetchone()[0]
        db.execute("INSERT INTO impact VALUES(?,?,?,?,?,?,?,'pending',?)",('note-recheck',pid,eid,'workflow_change','script:original','workflow:asset_design','上游变化',wb.clock()))
    seen=[]
    def judge(cid,stage,instruction,validate,**kwargs):
        assert 'private-report-binding' not in instruction
        assert '保持门厅位置' in instruction
        seen.append(instruction)
        answer=dict(needsRevision=False,reason='素材落实内容仍成立',quote='保持门厅位置')
        assert validate(answer)==[]
        return answer
    monkeypatch.setattr(wb,'_continuous_json',judge)
    wb._continuous_late_recheck(cid)
    assert len(seen)==1
    assert content['productionNoteResponses'][0]['reportVersionId']=='private-report-binding'
    with env.db() as db:
        assert json.loads(db.execute('SELECT content FROM version WHERE id=?',(vid,)).fetchone()[0])==original
        assert db.execute("SELECT state FROM impact WHERE id='note-recheck'").fetchone()[0]!='pending'
