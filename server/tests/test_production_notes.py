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


def test_07_ruling_keeps_own_notes_and_handoffs_with_validation_errors():
    b = basis()
    b['notes'] += [dict(id=key, note=key) for key in ('P03', 'P04', 'P05', 'P06')]
    records = [
        response('P01', 'asset_design', where='room'),
        response('P02', 'plan', 'assigned', reason='分镜负责'),
        response('P03', 'prompts', 'assigned', reason='提示词负责'),
        response('P04', 'plan', 'assigned', reason=''),
        dict(response('P05', 'plan', 'assigned', reason='分镜负责'), reportVersionId='report-old'),
        response('P06', 'plan', 'assigned', reason='分镜负责'),
        response('P06', 'plan', 'assigned', reason='重复登记'),
    ]
    content = dict(assets=[dict(id='room')], productionNoteResponses=records)
    material = dict(content=content, productionNotes=b['notes'],
                    current=dict(notes=b['notes'], responses=records, assignments=records))
    projected = pn.asset_ruling_material(material, content, b)

    assert [n['id'] for n in projected['productionNotes']] == ['P01', 'P04', 'P05', 'P06']
    remaining = [records[i] for i in (0, 3, 4, 5, 6)]
    assert projected['content']['productionNoteResponses'] == remaining
    assert projected['current']['responses'] == projected['current']['assignments'] == remaining
    assert projected['productionNoteHandoffs'] == {'plan': 1, 'prompts': 1}
    assert material['content']['productionNoteResponses'] == records
    assert len(material['productionNotes']) == 6


def test_07_scoped_candidate_is_adopted_and_08_inherits_valid_handoffs(tmp_path):
    import json
    from test_continuous_wake import run_record
    from test_image_assess import fixture
    from test_revision_review import discussion
    from workbench.executors.fake import draft, sections

    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    note = dict(id='P01', note='分镜中让门铃先入画', sceneIds=['场01'])
    report_id, _ = env.save_adopt(eid, 'stress', dict(retelling='门铃在门厅', scope='本集', diagnosis='故事成立',
                                                   issues=[], options=[], productionNotes=[note]), 'report')
    record = dict(response('P01', 'plan', 'assigned', reason='由分镜落实入画顺序'), reportVersionId=report_id)
    original = wb._continuous_version(env.art(eid, 'asset_design')['adopted_version_id'])
    base, _ = env.save_adopt(eid, 'asset_design', dict(original, productionNoteResponses=[record]), 'first-checklist')
    updated_card = dict(original['assets'][0], description='门厅木门上的铜制门铃')
    job = wb.create_task(eid, 'asset_design', '补门铃素材说明', base_version_id=base,
                         manuscript_scope={'assets': ['bell']}, command_id='checklist-patch')
    env.codex.script = [lambda req: draft(req, assets=json.dumps([updated_card]))]
    env.drain(job['runId'])
    candidate = env.art(eid, 'asset_design')['versions'][-1]
    assert candidate['id'] != base
    assert candidate['content'] == dict(original, assets=[updated_card], productionNoteResponses=[record])

    cid = run_record(env, eid, repairHistory={'asset_design:采用决定': [
        dict(reason='补门铃素材说明，并要求 P01 填 08 镜头号')
    ]})

    def judge(req):
        material = json.loads(sections(req.prompt)['judgment_materials'])
        assert material['scope'] == {'assets': ['bell']}
        assert material['after']['assets'] == [updated_card]
        assert material['productionNoteHandoffs'] == {'plan': 1}
        assert material['productionNotes'] == []
        assert material['revisionHistory'] == {'completedRounds': 1}
        assert 'P01' not in json.dumps(material)
        return discussion(req, action='adopt', reason='门铃素材说明已补齐，交接记录已核对。')

    env.codex.script = [judge]
    wb._continuous_adopt(cid, 'asset_design', candidate['id'])
    assert env.art(eid, 'asset_design')['adopted_version_id'] == candidate['id']
    with env.db() as db:
        handoff = pn.model_context(db, eid)
        assert handoff['notes'] == [note]
        assert handoff['assignments'] == [dict(record, stage='asset_design')]
        assert pn.check('plan', {}, pn.context(db, eid)) == ['制作提醒 P01 尚未回应（负责阶段：plan）']


def test_PN_T1_continuous_adoption_maps_missing_response_without_rewriting(tmp_path):
    from test_image_assess import fixture, reply
    from test_continuous_wake import run_record
    env,eid,_=fixture(tmp_path)
    art=env.art(eid,'asset_design')
    old=art['adopted_version_id']
    report,_=env.save_adopt(eid,'stress',dict(retelling='门铃在门厅',scope='本集',diagnosis='故事成立',issues=[],options=[],productionNotes=[dict(id='P01',note='保持门厅位置',sceneIds=['场01'])]),'report')
    candidate=env.wb.save_manual(art['id'],old,dict(notes='保留门厅位置'),'candidate')['versionId']
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design')
    initial=len(env.codex.calls)
    assignment=dict(id='P01',owner='asset_design',status='pending',whereIds=['bell'],reason='核对门铃位置')
    env.codex.script=[reply(dict(action='adopt',reason='清单可用，实图待看',noteAssignments=[assignment]))]
    env.wb._continuous_adopt(cid,'asset_design',candidate)
    assert not env.wb._continuous_record(cid)['cursor'].get('nextRepair')
    after=env.art(eid,'asset_design')
    assert after['adopted_version_id']==candidate and len(after['versions'])==len(art['versions'])+1
    assert len(env.codex.calls)==initial+1
    with env.db() as db:
        item,=pn.context(db,eid)['imageChecks']
        assert item['row']==dict(assignment,reportVersionId=report) and not item['verified']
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
    record=dict(id='P01',owner='asset_design',status='applied',whereIds=['bell'],reason='保持门厅位置',evidence=[dict(whereId='bell',quote='铜制门铃')])
    def write(req):
        material=json.loads(sections(req.prompt)['local_material'])
        assert 'reportVersionId' not in json.dumps(material)
        return draft(req,productionNoteResponses=json.dumps([record]))
    env.codex.script=[write]
    job=wb.create_task(eid,'asset_design','修正制作提醒回应',base_version_id=env.art(eid,'asset_design')['adopted_version_id'],
                       local_edit=dict(field='productionNoteResponses',id='P01',whereIds=['bell']),command_id='note-projection-write')
    env.drain(job['runId'])
    with env.db() as db:
        row_=db.execute('SELECT id,content FROM version WHERE source_run_id=?',(job['runId'],)).fetchone()
        assert row_ is not None
        content=json.loads(row_['content'])
        assert content['productionNoteResponses']==[dict(record,reportVersionId=report_id)]
        assert not pn.check('asset_design',content,pn.context(db,eid))
    manifest=wb.run_manifest(job['runId'])['manifest']
    assert manifest['localEdit']['id']=='P01'
    seen=[]
    def judge(req):
        materials=json.loads(sections(req.prompt)['judgment_materials'])
        assert materials['current']['responses']==[record]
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
        owner='asset_design',status='applied',whereIds=['bell'],reason='保持门厅位置',evidence=[dict(whereId='bell',quote='铜制门铃')])])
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
    findings,_=wb.delivery_problems(eid,'full')
    assert not any(p.get('impactId')=='note-recheck' for p in findings)
    assert not seen
    assert content['productionNoteResponses'][0]['reportVersionId']=='private-report-binding'
    with env.db() as db:
        assert json.loads(db.execute('SELECT content FROM version WHERE id=?',(vid,)).fetchone()[0])==original
