"""Real run ingestion and small fixture checks for 09 material continuation."""
import json
import pytest
from helpers import Env
from test_continuous_finishing import finishing_fixture
from test_image_assess import reply, assessment
from workbench.db import dumps
from workbench.errors import Conflict
from workbench import productionnotes, promptdraft


def valid_answer(value):
    return [] if isinstance(value,dict) and value.get('value')==1 else ['value 必须为 1']


def test_worksheet_selection_survives_rule_edit_but_checks_actual_candidate(tmp_path, monkeypatch):
    from workbench import expertrules, worksheetrefs

    env, case, cid, _ = finishing_fixture(tmp_path)
    wb = env.wb
    wb.save_episode_expert(case['eid'], 'codex')
    segment = dict(segment='G01', limit=1, candidates=[dict(key='boat', shots=['S01'])])
    material = dict(segments=[segment], candidateVersions={'boat': 'first'})
    selected = dict(segments={'G01': [dict(key='boat', shots=['S01'])]})
    env.codex.script = [reply(selected), reply(dict(segments={'G01': []}))]

    def select():
        return wb._continuous_bounded_json(
            cid, worksheetrefs.SELECTION, 'plan', '按镜头选图', material,
            lambda answer: worksheetrefs.selection_problems([segment], answer))

    saved = select()
    calls = len(env.codex.calls)
    rules = expertrules.rule_text()
    monkeypatch.setattr(expertrules, 'rule_text', lambda: rules + '\n规则文档文字更新')
    assert select() == saved and len(env.codex.calls) == calls
    material['candidateVersions']['boat'] = 'second'
    answer, stamp = select()
    assert answer == dict(segments={'G01': []}) and stamp != saved[1]
    assert len(env.codex.calls) == calls + 1


@pytest.mark.parametrize('provider',['codex','antigravity'])
def test_bounded_prompt_protocol_cache_and_no_version(tmp_path,provider):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid']
    wb.save_episode_expert(eid,provider)
    executor=env.codex if provider=='codex' else env.ag
    executor.strict_schema=provider=='codex'
    executor.script=[reply(dict(value=1))] if provider=='codex' else [lambda req:dict(kind='discussion',reply='{"value":1}',directorRequest='',fields={})]
    count=len(env.art(eid,'plan')['versions'])
    data=dict(shots=[dict(id='ONLY_ONCE',action='开门')])
    answer,basis=wb._continuous_bounded_json(cid,'test','one','reply 内填写 {"value":1}',data,valid_answer)
    calls=len(executor.calls)
    assert wb._continuous_bounded_json(cid,'test','one','reply 内填写 {"value":1}',data,valid_answer)==(answer,basis)
    assert len(executor.calls)==calls and len(env.art(eid,'plan')['versions'])==count
    req=executor.calls[-1];manifest=wb.run_manifest(req.run_id)['manifest']
    body_chars=sum(len(wb.store.read_blob(i['sha256']).decode()) for i in manifest['inputs'])
    print(f'BOUNDED_METRIC {provider} body_chars={body_chars} prompt_chars={len(req.prompt)}')
    assert {i['role'] for i in manifest['inputs']}=={'judgment_materials','judgment_instruction','expert_rules'}
    from workbench import expertrules
    assert json.loads(wb.store.read_blob(next(i['sha256'] for i in manifest['inputs'] if i['role']=='expert_rules')))['rule']==expertrules.rule_text()
    assert expertrules.SECTION in req.prompt
    assert req.prompt.count('ONLY_ONCE')==1 and 'kind=draft' not in req.prompt and '可写字段' not in req.prompt
    assert req.schema is None and req.reply_format=='fields-v2'
    assert '直接提交' in req.prompt and 'reply 内填写' not in req.prompt
    assert '"changes": []' not in req.prompt and '"fields": {}' not in req.prompt
    with env.db() as db:
        msg=db.execute("SELECT payload FROM message WHERE run_id=? AND role='assistant'",(req.run_id,)).fetchone()
    assert json.loads(msg[0])['internalJudgment']=='test'


def test_business_retry_has_previous_answer_specific_error_and_same_materials(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb
    wb.save_episode_expert(case['eid'],'codex')
    env.codex.script=[reply(dict(value=9)),reply(dict(value=1))]
    answer,_=wb._continuous_bounded_json(cid,'test','one','填写 value',dict(shots=['last-shot']),valid_answer)
    assert answer==dict(value=1)
    assert '"value": 9' in env.codex.calls[-1].prompt and 'value 必须为 1' in env.codex.calls[-1].prompt
    assert env.codex.calls[-1].prompt.count('last-shot')==1
    receipt=wb._continuous_record(cid)['cursor']['judgmentReceipts']['test:one']
    assert len(receipt['attempts'])==2 and receipt['attempts'][0]['problems']


def test_binding_updates_existing_without_erasing_director_or_other_source(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid'];vid=case['img']['versionId']
    plan=env.art(eid,'plan')['adopted_version_id']
    wb.mark_image(eid,vid,'required',shot_ids=['S01'],requirement=dict(reason='导演指定',targetSegments=['G01']))
    original=wb._continuous_image_rule(eid,vid)
    wb._continuous_bind(cid,vid,['S02'],plan,'material','b1','参考',original)
    first=wb._continuous_image_rule(eid,vid)
    assert first['shotIds']==['S01','S02'] and first['selectedBy']=='user'
    wb._continuous_bind(cid,vid,['S03'],plan,'product:p','b2','入景',first)
    wb._continuous_bind(cid,vid,['S03'],plan,'material','b3','更新',wb._continuous_image_rule(eid,vid))
    rule=wb._continuous_image_rule(eid,vid)
    assert rule['shotIds']==['S01','S03'] and set(rule['targetSegments'])=={'G01','G02'}
    with pytest.raises(Conflict):wb._continuous_bind(cid,vid,['S02'],plan,'material','b4','过时',original)
    wb.mark_image(eid,vid,'required')
    assert wb._continuous_image_rule(eid,vid)==rule
    with env.db() as db:assert db.execute("SELECT count(*) FROM image_choice WHERE asset_version_id=? AND mark='required'",(vid,)).fetchone()[0]==1


def test_explicit_mark_updates_shots_omission_preserves(tmp_path):
    env,case,_,_=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid'];vid=case['img']['versionId']
    wb.mark_image(eid,vid,'required');wb.mark_image(eid,vid,'required',shot_ids=['S02'])
    wb.mark_image(eid,vid,'required')
    assert wb._continuous_image_rule(eid,vid)['shotIds']==['S02']


def test_note_projection_keeps_notes_and_responses_without_stage_bodies(tmp_path):
    env,case,_,_=finishing_fixture(tmp_path)
    with env.db() as db:
        full=productionnotes.context(db,case['eid']);small=productionnotes.model_context(db,case['eid'])
    assert 'stages' in full and 'stages' not in small
    assert full['notes']==small['notes'] and 'shots' not in dumps(small)


def test_required_scene_gets_shot_scope_and_reuses_without_call(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path,True);wb=env.wb;eid=case['eid']
    image=env.image(case['pid'],eid,name='街景',category='scene',rgb=(50,60,70))['versionId']
    wb.mark_image(eid,image,'required',requirement=dict(reason='街景参考',targetSegments=['G01']))
    with env.db() as db:
        r=db.execute('SELECT d.* FROM required_image_details d JOIN image_choice c ON c.id=d.choice_id WHERE c.asset_version_id=?',(image,)).fetchone()
        body=json.loads(r['details']);body['selectedBy']='agent'
        db.execute('UPDATE required_image_details SET details=? WHERE choice_id=?',(dumps(body),r['choice_id']))
    wb.save_episode_expert(eid,'codex')
    env.codex.script=[reply(dict(bindings=[dict(needKey=image,versionId=image,shotIds=['S01'],reason='场景参考',unresolvedReason='')]))]
    wb._continuous_required_bindings(cid)
    calls=len(env.codex.calls)
    wb._continuous_required_bindings(cid)
    assert len(env.codex.calls)==calls
    assert wb._continuous_image_rule(eid,image)['shotIds']==['S01']
    result=promptdraft.draft(wb,eid)
    assert next(r for r in result['segments']['G01']['refs'] if r['assetVersionId']==image)['shots']==['S01']


def test_prop_alignment_preserves_observed_state_and_full_segment_conflict(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path,True);wb=env.wb
    wb.save_episode_expert(case['eid'],'codex')
    image=case['img']['versionId'];raw=assessment(image,props={'door-old':'关闭'})
    shots=[dict(id='S01',propStates={'door':'关闭'},visibleRoles=[]),dict(id='S02',propStates={'door':'打开'},visibleRoles=[])]
    env.codex.script=[reply(dict(mappings=[dict(source='door-old',target='door',mode='state',reason='观察与镜头均为同一扇门')],combined=False,otherUses={}))]
    props,_,_=wb._continuous_reference_props(cid,'G01',dict(shots=['S01']),shots,raw)
    assert props=={'door':'关闭'} and raw['props']=={'door-old':'关闭'}
    from workbench.shotrefs import validate_scope,Shot
    with pytest.raises(ValueError,match='状态冲突'):
        validate_scope(dict(id='G01',identity_bindings={}),dict(shots=['S01']),dict(id='img',type='image',category='scene'),
                       {'S01':Shot(props={'door':{'关闭'}}),'S02':Shot(props={'door':{'打开'}})}, {},dict(prominent_props=props))


def product_fixture(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path,config='puggy');wb=env.wb;eid=case['eid']
    wb.use_project_product(eid,'15','product')
    image=env.image(case['pid'],eid,name='椅背靠垫场景',category='scene',rgb=(100,120,130))['versionId']
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=[dict(id='product-scene',kind='scene',title='椅背靠垫场景',description='椅背有靠垫',imagePrompt='椅背有靠垫',sceneIds=[],productCode='15')]),'product-design')
    with env.db() as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='product-scene'",(image,eid))
        cursor=wb._continuous_record(cid)['cursor'];wb._continuous_reconcile(db,eid,cursor)
        db.execute('UPDATE continuous_run SET cursor=? WHERE id=?',(dumps(cursor),cid))
    wb.save_episode_expert(eid,'codex')
    return env,case,cid,image


def test_existing_product_record_repairs_lost_binding_without_model(tmp_path):
    env,case,cid,image=product_fixture(tmp_path);wb=env.wb;eid=case['eid']
    wb.save_product_placement(eid,'15','S01','靠垫朝外',image,'椅背可见靠垫','placement')
    wb.mark_image(eid,image,'required')
    before=len(env.codex.calls)
    wb._continuous_products(cid);wb._continuous_products(cid)
    assert len(env.codex.calls)==before
    assert wb._continuous_image_rule(eid,image)['shotIds']==['S01']


def test_product_judgment_persists_before_write_and_resumes_without_call(tmp_path,monkeypatch):
    env,case,cid,image=product_fixture(tmp_path);wb=env.wb;eid=case['eid']
    monkeypatch.setattr(wb,'_continuous_existing_assessment',lambda e,v:assessment(v,props={},observation='场景椅背有靠垫'))
    env.codex.script=[reply(dict(placements=[dict(code='15',shotId='S01',intent='靠垫朝外')],unresolvedReason=''))]
    original=wb.save_product_placement
    def crash(*args,**kwargs):raise RuntimeError('simulated write interruption')
    monkeypatch.setattr(wb,'save_product_placement',crash)
    with pytest.raises(RuntimeError,match='interruption'):wb._continuous_products(cid)
    calls=len(env.codex.calls)
    monkeypatch.setattr(wb,'save_product_placement',original)
    wb._continuous_products(cid);wb._continuous_products(cid)
    assert len(env.codex.calls)==calls
    assert wb._continuous_image_rule(eid,wb.use_project_product(eid,'15','product')['versionId'])['shotIds']==['S01']
    with env.db() as db:assert db.execute('SELECT count(*) FROM product_placement WHERE episode_id=?',(eid,)).fetchone()[0]==1


def test_reconcile_preserves_receipts_relevant_input_change_rejudges(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid']
    wb.save_episode_expert(eid,'codex');env.codex.script=[reply(dict(value=1)),reply(dict(value=1))]
    wb._continuous_bounded_json(cid,'test','one','value=1',dict(scope=1),valid_answer)
    cursor=wb._continuous_record(cid)['cursor'];receipt=cursor['judgmentReceipts']
    with env.db() as db:
        wb._continuous_reconcile(db,eid,cursor)
        assert cursor['judgmentReceipts']==receipt
        db.execute('UPDATE continuous_run SET cursor=? WHERE id=?',(dumps(cursor),cid))
    count=len(env.codex.calls)
    wb._continuous_bounded_json(cid,'test','one','value=1',dict(scope=1),valid_answer)
    assert len(env.codex.calls)==count
    wb._continuous_bounded_json(cid,'test','one','value=1',dict(scope=2),valid_answer)
    assert len(env.codex.calls)==count+1


def test_combined_identity_extra_scope_requires_per_shot_prop(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid'];wb.save_episode_expert(eid,'codex')
    image=case['img']['versionId']
    shots=[dict(id='S01',visibleRoles=['cat'],propStates={'car':'停放'}),dict(id='S02',visibleRoles=[],propStates={'car':'停放'})]
    env.codex.script=[reply(dict(mappings=[dict(source='car',target='car',mode='state',reason='图内车辆供两个镜头参考')],combined=True,otherUses={'S02':'car'}))]
    props,combined,other=wb._continuous_reference_props(cid,'G01',dict(shots=['S01','S02']),shots,assessment(image,props={'car':'停放'}),['cat'])
    from workbench.shotrefs import validate_scope,Shot
    validate_scope(dict(id='G01',identity_bindings={'cat':'img'}),dict(shots=['S01','S02']),dict(id='img',type='image',category='character'),
        {'S01':Shot(roles={'cat'},props={'car':{'停放'}}),'S02':Shot(props={'car':{'停放'}})}, {'img':'cat'},dict(prominent_props=props,combined=combined,other_uses=other))


def test_partial_product_write_does_not_mistake_subset_for_complete_history(tmp_path,monkeypatch):
    env,case,cid,image=product_fixture(tmp_path);wb=env.wb;eid=case['eid']
    monkeypatch.setattr(wb,'_continuous_existing_assessment',lambda e,v:assessment(v,props={}))
    records=[dict(code='15',shotId=s,intent='靠垫朝外') for s in ['S01','S02']]
    env.codex.script=[reply(dict(placements=records,unresolvedReason=''))]
    original=wb.save_product_placement;calls=[]
    def crash(*args,**kwargs):
        calls.append(args[2])
        if len(calls)==2:raise RuntimeError('second write interrupted')
        return original(*args,**kwargs)
    monkeypatch.setattr(wb,'save_product_placement',crash)
    with pytest.raises(RuntimeError):wb._continuous_products(cid)
    count=len(env.codex.calls)
    monkeypatch.setattr(wb,'save_product_placement',original)
    wb._continuous_products(cid)
    assert len(env.codex.calls)==count
    assert wb._continuous_image_rule(eid,wb.use_project_product(eid,'15','product')['versionId'])['shotIds']==['S01','S02']


def test_new_required_binding_invalidates_old_prompt_receipt(tmp_path):
    env,case,cid,vid=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid']
    image=env.image(case['pid'],eid,name='新场景',category='scene',rgb=(80,90,100))['versionId']
    wb.mark_image(eid,image,'required',shot_ids=['S02'])
    assert wb._continuous_reference_gaps(eid,wb._continuous_version(vid))=={'G01':[dict(versionId=image,name='新场景',shotIds=['S02'],reason='')]}
    content=wb._continuous_version(vid)
    content['segments']['G01']['refs'].append(dict(kind='image',assetVersionId=image,shots=['S02']))
    assert not wb._continuous_reference_gaps(eid,content)


def test_manual_resume_retries_failed_business_reply_but_not_success(tmp_path):
    from workbench.continuous import Halt
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;wb.save_episode_expert(case['eid'],'codex')
    env.codex.script=[reply(dict(value=0)),reply(dict(value=2)),reply(dict(value=1))]
    with pytest.raises(Halt):wb._continuous_bounded_json(cid,'test','one','value=1',{},valid_answer)
    rec=wb._continuous_record(cid)
    assert rec['state']=='waiting_external' and not rec['cursor'].get('nextRepair') and rec['cursor'].get('blocks')
    from workbench.db import transaction
    with transaction(wb.db_path) as db:db.execute("UPDATE continuous_run SET state='running',reason=NULL WHERE id=?",(cid,))
    count = len(env.codex.calls)
    with pytest.raises(Halt):
        wb._continuous_bounded_json(cid,'test','one','value=1',{},valid_answer)
    assert len(env.codex.calls)==count
    wb.save_episode_expert(case['eid'],'codex','changed-model')
    with transaction(wb.db_path) as db:
        db.execute("UPDATE continuous_run SET state='failed' WHERE id=?", (cid,))
        wb._claim_resume(db, cid)
    answer,_=wb._continuous_bounded_json(cid,'test','one','value=1',{},valid_answer)
    assert answer==dict(value=1)
    attempts=wb._continuous_record(cid)['cursor']['judgmentReceipts']['test:one']['attempts']
    assert len(attempts)==3 and env.codex.calls[-1].model=='changed-model'
    assert wb._continuous_bounded_json(cid,'test','one','value=1',{},valid_answer)[0]==answer
    assert len(env.codex.calls)==count+1


def test_overlapping_ai_uses_can_change_without_losing_director_scope(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;eid=case['eid'];vid=case['img']['versionId'];plan=env.art(eid,'plan')['adopted_version_id']
    wb.mark_image(eid,vid,'required',shot_ids=['S01'])
    for source,basis,shots in [('material','a',['S02']),('product:p','b',['S02']),('material','c',['S03']),('product:p','d',['S03'])]:
        wb._continuous_bind(cid,vid,shots,plan,source,basis,'测试用途',wb._continuous_image_rule(eid,vid))
    assert wb._continuous_image_rule(eid,vid)['shotIds']==['S01','S03']


def test_identity_accessories_keep_evidence_and_inherit_use(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb
    wb.save_episode_expert(case['eid'],'codex')
    raw=assessment(case['img']['versionId'],props={'necklace':'金色','shoulder-bag':'肩上'})
    shots=[dict(id='S01',visibleRoles=['woman'],action='双手送毛巾',propStates={'towel':'折叠'})]
    answer=dict(mappings=[dict(source=k,target='',mode='background',reason='仅供身份，不借用附带物状态') for k in raw['props']],combined=False,otherUses={})
    env.codex.script=[reply(answer)]
    result=wb._continuous_reference_props(cid,'G01',dict(shots=['S01']),shots,raw,['woman'],prompt_text='双手送毛巾',usage_conclusion=dict(action='continue',conflicts=[]))
    assert result==({},False,None)
    assert raw['props']=={'necklace':'金色','shoulder-bag':'肩上'}
    req=env.codex.calls[-1]
    texts=wb.store.manifest_texts(wb.run_manifest(req.run_id)['manifest'])
    materials=json.loads(next(x['text'] for x in texts if x['role']=='judgment_materials'))
    assert materials['usedPropIds']==['towel'] and materials['promptText']=='双手送毛巾'
    assert materials['usageConclusion']['action']=='continue'
    with env.db() as db:
        assert db.execute('SELECT t.stage FROM task t JOIN run r ON r.task_id=t.id WHERE r.id=?',(req.run_id,)).fetchone()[0]=='prompts'
    count=len(env.codex.calls)
    wb._continuous_reference_props(cid,'G01',dict(shots=['S01']),shots,raw,['woman'],prompt_text='双手送毛巾',usage_conclusion=dict(action='continue',conflicts=[]))
    assert len(env.codex.calls)==count


def test_registered_prop_cannot_be_hidden_as_accessory(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;wb.save_episode_expert(case['eid'],'codex')
    raw=assessment(case['img']['versionId'],props={'bag':'肩上'})
    shots=[dict(id='S01',visibleRoles=['woman'],action='拿起包',propStates={'bag':'手中'})]
    env.codex.script=[reply(dict(mappings=[dict(source='bag',target='',mode='background',reason='附带物')],combined=False,otherUses={})),
                      reply(dict(mappings=[dict(source='bag',target='bag',mode='state',reason='动作道具')],combined=False,otherUses={}))]
    result=wb._continuous_reference_props(cid,'G01',dict(shots=['S01']),shots,raw,['woman'])
    assert result[0]=={'bag':'肩上'}
    assert '不能将当前镜头使用的道具隐藏为背景' in env.codex.calls[-1].prompt


def test_missing_action_prop_is_business_issue_not_format_retry(tmp_path):
    from workbench.continuous import Halt
    env,case,cid,_=finishing_fixture(tmp_path);wb=env.wb;wb.save_episode_expert(case['eid'],'codex')
    raw=assessment(case['img']['versionId'],props={'bag':'肩上'})
    shots=[dict(id='S01',visibleRoles=['woman'],action='拿起包',propStates={})]
    env.codex.script=[reply(dict(mappings=[dict(source='bag',target='',mode='unresolved',reason='正文用到包但未登记',shotId='S01',quote='拿起包')],combined=False,otherUses={}))]
    before=len(env.codex.calls)
    from workbench.continuous import UserChange
    with pytest.raises(UserChange):wb._continuous_reference_props(cid,'G01',dict(shots=['S01']),shots,raw,['woman'])
    assert len(env.codex.calls)==before+1
    assert '拿起包' in wb._continuous_record(cid)['reason']


def test_releasing_optional_art_preserves_other_shot_bindings(tmp_path):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid, vid = env.wb, case['eid'], case['img']['versionId']
    plan_id = env.art(eid, 'plan')['adopted_version_id']
    wb._continuous_bind(cid, vid, ['S01'], plan_id, 'scene', 'scene', '空镜', None)
    wb._continuous_bind(cid, vid, ['S03'], plan_id, 'worksheet', 'art', '场景延续',
                        wb._continuous_image_rule(eid, vid))
    wb.bind_required_image(eid, vid, [], plan_id, 'worksheet', 'revision', '分镜已修订',
                           wb._continuous_image_rule(eid, vid))
    rule = wb._continuous_image_rule(eid, vid)
    assert rule['shotIds'] == ['S01'] and rule['targetSegments'] == ['G01']
    assert {k for k,v in rule['autoBindings'].items() if not v.get('inactive')} == {'scene'}
    assert rule['autoBindings']['worksheet']['inactive']


@pytest.mark.parametrize('resume_stopped', [False, True], ids=['accepted-handoff', 'paused-R09'])
def test_e50_adopted_product_shot_never_returns_from_prompts_to_plan(tmp_path, monkeypatch, resume_stopped):
    """An accepted placement survives a changed shot fingerprint and a stopped legacy review."""
    from test_continuous_wake import run_record
    from workbench import promptdraft, revisionreview
    from workbench.continuous import UserChange
    from workbench.db import transaction

    segments = {f'SEG0{i}': [4000] for i in range(1, 10)}
    segments['SEG09'] = [1000,1000,1000,1000]
    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments=segments, deliver=False)
    pid, eid = case['pid'], case['eid']
    wb.save_episode_expert(eid, 'codex')

    # Register uploaded tote-bag product and minimum=1 rule purely inside isolated DB.
    prod_img = env.image(pid, eid, name='Tote Bag', category='product_reference', rgb=(180, 140, 90))
    prod_vid = prod_img['versionId']
    prod_meta = dict(
        code='tote-01',
        name='Canvas Tote Bag',
        origin='episode_upload',
        sha256=wb.asset_version(prod_vid)['sha256'],
        allVersionIds=[prod_vid],
    )
    with transaction(wb.db_path) as db:
        db.execute("INSERT OR REPLACE INTO episode_product_rule VALUES(?,1)", (eid,))
        db.execute("INSERT INTO episode_product VALUES(?,?,?,?)", (eid, 'tote-01', prod_vid, dumps(prod_meta)))

    plan_r01_id = env.art(eid, 'plan')['adopted_version_id']
    plan_r01 = wb._continuous_version(plan_r01_id)
    first_shot = next(s['id'] for s in plan_r01['shots'] if s['segment'] == 'SEG01')
    third_shot = next(s['id'] for s in plan_r01['shots'] if s['segment'] == 'SEG03')

    # 17:54: Tote bag registered on SEG01 first_shot against R01 and marked required; initial 09 candidate drafted.
    wb.save_product_placement(eid, 'tote-01', first_shot, '女主人肩背托特包入场', prod_vid, '', 'p-r01')
    wb.mark_image(eid, prod_vid, 'required', [first_shot], command_id='req-r01')
    prompts_doc = promptdraft.draft(wb, eid)
    assert any(r.get('assetVersionId') == prod_vid for r in prompts_doc['segments']['SEG01']['refs'])

    # 19:02: 08 local revision lowers camera angle on first_shot and adopts R02 with revisionAcceptance.
    plan_r02 = json.loads(json.dumps(plan_r01))
    for shot in plan_r02['shots']:
        if shot['id'] == first_shot:
            shot['camera'] = '压低机位向内收构图'
            shot['action'] = shot.get('action', '') + '，机位压低'
    plan_r02_id, _ = env.save_adopt(eid, 'plan', plan_r02, 'plan-r02')
    cid = run_record(env, eid, stage='plan', progressStage='plan')
    wb._continuous_bind(cid, prod_vid, [first_shot], plan_r02_id, 'product:tote-01', 'b-r02', '沿用商品镜头', wb._continuous_image_rule(eid, prod_vid))
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,0)",
            ('rev-acc-r02', cid, eid, 'plan', 'expert_judgment', plan_r02_id, '局部验收通过',
             dumps(dict(decision='adopt', acceptance=dict(checked=['SEG01']))), ),
        )
    assert wb.adoption_gate(plan_r02_id).get('revisionAcceptance') is not None

    # Confirm precondition: product_placement is now stale on first_shot!
    pre = wb.product_placements(eid, check_prompt_refs=False)
    assert pre['verified'] == 0 and pre['records'][0]['issue'] == '关联镜头已变动，须复核入景位置'

    if resume_stopped:
        art = env.art(eid, 'prompts')
        previous = wb.save_manual(art['id'], case['prompts'], prompts_doc, 'director-start-round')['versionId']
        for number in range(3, 10):
            # Reconstitute old completed runs with their own task and saved prompt file.
            job = wb.create_task(eid, 'prompts', '历史独立稿', base_version_id=previous, prompt_segments=['SEG01'])
            with transaction(wb.db_path) as db:
                previous = wb._new_version(db, art['id'], previous, 'ai', dict(prompts_doc, notes=f'第 {number} 版'),
                                           run_id=job['runId'], continuous_id=cid)
                wb._finish(job['runId'], 'succeeded', db=db)
        cand_vid = previous
    else:
        cand_vid = wb.save_manual(env.art(eid, 'prompts')['id'], case['prompts'], prompts_doc, 'cand-09')['versionId']
    env.review_segments(cand_vid, list(segments), cid='cand-rev')

    wb._continuous_internal_version(cid, cand_vid)
    wb._set_prompt_candidate(cid, cand_vid)

    # The original R09 hold had already been released before the separate manual pause.
    if resume_stopped:
        from workbench.continuous import Halt
        from workbench.stressrepairs import adopted
        with transaction(wb.db_path) as db:
            db.execute("UPDATE artifact SET adopted_version_id=NULL WHERE episode_id=? AND stage IN ('prompts','publish')", (eid,))
            base = adopted(db, eid)
        wb._continuous_cursor(cid, base=base)
        # Automatic R09 holds no longer apply. The later director pause is independent.
        with env.db() as db:
            stamp = wb._continuous_user_stamp(db,eid,wb._continuous_record(cid)['cursor']['ownedRuns'])
        wb._continuous_cursor(cid,pendingUserChange=False,userStamp=stamp)
    wb._continuous_checkpoint(cid)
    if resume_stopped:
        job = wb.create_task(eid, 'plan', '仅复核已变动镜头的商品落点是否仍成立。',
                             discussion_only=True, creation_role='expert',
                             bounded_judgment=dict(kind='商品镜头复核', materials={}),
                             workspace_revision=env.art(eid, 'plan')['revision'])
        stopped = job['runId']
        with transaction(wb.db_path) as db:
            assert db.execute('SELECT display_no FROM version WHERE id=?', (cand_vid,)).fetchone()[0] == 9
            wb._finish(stopped, 'stopped', reason='沿用已完成步骤，本轮不再派发', db=db)
            db.execute("UPDATE continuous_run SET state='paused', pause_requested=1 WHERE id=?", (cid,))
        wb._continuous_cursor(cid, stage='plan', progressStage='prompts', phase='judgment',
                              judgmentKind='商品镜头复核', queue=[stopped], runId=stopped,
                              judgmentReceipts={'商品镜头复核:' + plan_r02_id: dict(attempts=[dict(runId=stopped)])})

    def placement():
        with env.db() as db:
            return dict(db.execute('SELECT * FROM product_placement WHERE episode_id=?', (eid,)).fetchone())

    old_placement = placement()
    before_versions = len(env.art(eid, 'prompts')['versions'])
    with env.db() as db:
        before_prompt_tasks = db.execute("SELECT count(*) FROM run r JOIN task t ON t.id=r.task_id WHERE t.stage='prompts'").fetchone()[0]
        before_tasks = db.execute('SELECT count(*) FROM task').fetchone()[0]
    before_calls = {provider: len(ex.calls) for provider, ex in wb.executors.items()}
    if resume_stopped:
        class PromptAccepted(BaseException):
            pass

        finish = wb._continuous_finish_stages
        def finish_through_adoption(run):
            cursor = wb._continuous_record(run)['cursor']
            assert cursor['stage'] == 'prompts' and not cursor.get('judgmentKind')
            assert stopped not in cursor['queue']
            assert finish(run) is True
            return True
        def enter_publication(run, stage):
            assert stage == 'publish'
            assert env.art(eid,'prompts')['adopted_version_id']==cand_vid
            raise PromptAccepted()
        monkeypatch.setattr(wb,'_continuous_stage',enter_publication)

        monkeypatch.setattr(wb, '_continuous_finish_stages', finish_through_adoption)
        with pytest.raises(PromptAccepted):
            wb.resume_continuous(cid, 'resume-e50')
        assert wb._continuous_record(cid)['cursor']['stage'] == 'prompts'
        with env.db() as db:
            assert db.execute('SELECT status FROM run WHERE id=?', (stopped,)).fetchone()[0] == 'stopped'
    else:
        assert wb._continuous_finish_stages(cid) is True

    from workbench import timeline
    new_hash = timeline.V2_SHOT_PREFIX + timeline.shot_fingerprint(next(s for s in plan_r02['shots'] if s['id'] == first_shot))
    assert old_placement['shot_hash'] != new_hash
    assert placement() == dict(old_placement, shot_hash=new_hash)
    assert before_calls == {provider: len(ex.calls) for provider, ex in wb.executors.items()}
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == before_tasks
    # Verify: ZERO prompt-writing tasks dispatched and ZERO new prompt versions created!
    with transaction(wb.db_path) as db:
        after_prompt_tasks = db.execute(
            "SELECT count(*) FROM run r JOIN task t ON t.id=r.task_id WHERE t.stage='prompts'"
        ).fetchone()[0]
    assert after_prompt_tasks == before_prompt_tasks
    assert len(env.art(eid, 'prompts')['versions']) == before_versions
    assert env.art(eid, 'prompts')['adopted_version_id'] == cand_vid
    assert wb.product_placements(eid)['verified'] == 1

    if resume_stopped:
        receipt = wb.adoption_gate(cand_vid)['effectiveRelease']
        assert receipt['effectiveCount'] == 7 and receipt['versionId'] == cand_vid
        from workbench.h3rework import shot_window_mapping
        assert sum(len(shot_window_mapping(entry['txt'],[s for s in plan_r02['shots'] if s['segment']==sid]))
                   for sid,entry in wb._continuous_version(cand_vid)['segments'].items()) == 12
        assert finish(cid) is True
        assert before_calls == {provider: len(ex.calls) for provider, ex in wb.executors.items()}
        return

    # Part 2: Genuine missing product reference in SEG03 -> ONLY SEG03 may be targeted for prompt repair!
    with transaction(wb.db_path) as db:
        db.execute("UPDATE episode_product_rule SET minimum=2 WHERE episode_id=?", (eid,))
    prod2 = env.image(pid, eid, name='Cat Mug', category='product_reference', rgb=(90, 140, 180))
    prod2_vid = prod2['versionId']
    prod2_meta = dict(
        code='mug-02',
        name='Cat Ceramic Mug',
        origin='episode_upload',
        sha256=wb.asset_version(prod2_vid)['sha256'],
        allVersionIds=[prod2_vid],
    )
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO episode_product VALUES(?,?,?,?)", (eid, 'mug-02', prod2_vid, dumps(prod2_meta)))
    wb.save_product_placement(eid, 'mug-02', third_shot, '桌上摆放猫马克杯', prod2_vid, '', 'p-mug')
    wb.mark_image(eid, prod2_vid, 'required', [third_shot], command_id='req-mug')

    # Candidate prompts omit prod2_vid from SEG03.
    cand2_doc = json.loads(json.dumps(prompts_doc))
    cand2_doc['notes'] = 'test missing mug in SEG03'
    cand2_vid = wb.save_manual(env.art(eid, 'prompts')['id'], cand_vid, cand2_doc, 'cand2-09')['versionId']
    wb._continuous_internal_version(cid, cand2_vid)
    wb._continuous_cursor(cid, finishingReceipt=None, promptCandidate=cand2_vid)

    # 2a) Direct adopt gate sets nextRepair.segments to ONLY ['SEG03'] with zero segment-guessing calls.
    codex_before_part2 = len(env.codex.calls)
    with pytest.raises(UserChange):
        wb._continuous_adopt(cid, 'prompts', cand2_vid)
    repair = wb._continuous_record(cid)['cursor']['nextRepair']
    assert repair['stage'] == 'prompts'
    assert repair['segments'] == ['SEG03']
    assert [c for c in env.codex.calls[codex_before_part2:] if c.purpose != 'expert_rule'] == []

    # 2b) Full _continuous_finish_stages revises ONLY SEG03 (other 8 segments untouched and zero dispatches).
    wb._continuous_cursor(cid, nextRepair=None, finishingReceipt=None, promptCandidate=cand2_vid)
    before_all_runs = {c.run_id for a in wb.executors.values() for c in a.calls}
    assert wb._continuous_finish_stages(cid) is True
    writer_calls = [
        c for a in wb.executors.values() for c in a.calls
        if c.run_id not in before_all_runs and c.purpose in ('create', 'revise')
    ]
    assert len(writer_calls) == 1
    w_manifest = wb.run_manifest(writer_calls[0].run_id)['manifest']
    assert w_manifest.get('promptSegments') == ['SEG03']
    final_prompts = wb._continuous_version(env.art(eid, 'prompts')['adopted_version_id'])
    for other_sid in segments:
        if other_sid != 'SEG03':
            assert final_prompts['segments'][other_sid] == cand2_doc['segments'][other_sid]
    assert wb.product_placements(eid)['verified'] == 2


@pytest.mark.parametrize('scenario', ['damaged-registration', 'assigned-with-false-quote'])
def test_prompt_registration_only_preserves_prose_and_adopts(tmp_path, scenario):
    from workbench.stressrepairs import adopted
    env, case, cid, vid = finishing_fixture(tmp_path, True)
    wb, eid = env.wb, case['eid']
    content = wb._continuous_version(vid)
    if scenario == 'damaged-registration':
        content['productionNoteResponses'] = '旧版错误结构'
    else:
        note = dict(id='P01', note='提示词须交代门厅位置', sceneIds=[])
        # Persist a real 06 report and a 07 assignment in this isolated episode.
        with env.db() as db:
            stress = db.execute("SELECT id FROM artifact WHERE episode_id=? AND stage='stress'", (eid,)).fetchone()[0]
            report = wb._new_version(db, stress, None, 'manual', dict(productionNotes=[note]))
            db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (report, stress))
            design = db.execute("SELECT id,adopted_version_id FROM artifact WHERE episode_id=? AND stage='asset_design'", (eid,)).fetchone()
            doc = json.loads(db.execute("SELECT content FROM version WHERE id=?", (design[1],)).fetchone()[0])
            doc['productionNoteResponses'] = [dict(id='P01', owner='prompts', status='assigned',
                                                   reason=note['note'], reportVersionId=report)]
            enriched = wb._new_version(db, design[0], design[1], 'manual', doc)
            db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (enriched, design[0]))
            basis = productionnotes.context(db,eid)
            assert basis['reportVersionId'] == report
            assert productionnotes.coverage_status('prompts',content,basis)['missing'] == ['P01']
        env.codex.script = [reply(dict(segments=['G01'])), reply(dict(resolutions=[
            dict(id='P01', mode='record_only', whereIds=['G01'], reason='声称完成',
                 evidence=[dict(segmentId='G01', quote='这是正文中不存在的引文')])]))]
    version = wb.save_manual(env.art(eid,'prompts')['id'], vid, content, 'candidate-registration')['versionId']
    with env.db() as db:
        base = adopted(db,eid)
        stamp = wb._continuous_user_stamp(db,eid,[])
        start = db.execute('SELECT max(rowid) FROM run').fetchone()[0]
    wb._continuous_cursor(cid, base=base, userStamp=stamp, pendingUserChange=False, stage='prompts',
                          progressStage='prompts', userDrafts={'prompts':version}, promptCandidate=version)
    assert wb._repair_prompt_notes(cid,version) == version
    wb._continuous_stage(cid,'prompts')
    assert wb._continuous_finish_stages(cid)
    assert env.art(eid,'prompts')['adopted_version_id'] == version
    assert wb._continuous_record(cid)['state'] == 'running'
    result = wb._continuous_version(version)
    assert result['segments'] == content['segments']
    assert result.get('productionNoteResponses') == content.get('productionNoteResponses')
    with env.db() as db:
        runs = db.execute("SELECT r.id FROM run r JOIN task t ON t.id=r.task_id "
                          "WHERE t.episode_id=? AND t.stage='prompts' AND r.rowid>? "
                          "AND r.purpose IN ('create','revise') ORDER BY r.rowid", (eid,start)).fetchall()
    packets = [wb.run_manifest(r[0])['manifest'] for r in runs]
    assert all(p.get('contextProfile') == 'bounded_judgment' for p in packets), packets
    assert packets == []  # Neither missing nor damaged records trigger a 09 model request.


def test_e51_failed_ruling_reuses_saved_second_reply_and_orders_exact_scope(tmp_path):
    from test_note_protocol import _e51_fixture
    from workbench.continuous import Halt, UserChange
    from workbench.db import transaction

    env, wb, _, cid, vid, _, _ = _e51_fixture(tmp_path)
    # Verbatim second reply from the failed E51 adoption decision.
    raw = '{"action":"revise","reason":"前次返修未全部落实：neighbor_identity.keyVisual 仍为 false，与 notes 明示的 keyVisual 三项不一致；P02/P05/P09 仍登记为 applied，且 P05/P09 的 reason 未改为待实图核验，P09 的 whereIds 仍包含已核验的 milo_identity、leo_identity 和已提供的 product_coaster_07。请局部修正：1）neighbor_identity.keyVisual 改为 true；2）P02 保持 owner=asset_design，status=pending，whereIds 仅 main_bird_identity，reason 写待实图核验主鸟黑顶黑喉、白颊、灰背、浅黄腹、左翅小白斑及与背景鸟区分；3）P05 owner=asset_design，status=pending，whereIds 仅 woman_costume_c01、neighbor_identity，reason 写待实图核验女主人C01灰绿长袖蓝牛仔裤和邻居同一中年男性外观，S02英语短句与猫无对白已在正文补充，不作待验图；4）P09 owner=asset_design，status=pending，whereIds 仅 scene_bird_window、prop_feeder、prop_tray、prop_mat、neighbor_identity、main_bird_identity，reason 写待实图核验无中文或仅英文，已核验的 milo_identity、leo_identity 与已提供的 product_coaster_07 不列入。除上述外不改素材卡正文及其他登记。","assetIds":["neighbor_identity"],"localEdit":{"field":"assets","id":"neighbor_identity"},"reminderEdits":[{"id":"P02","expectedResponse":{"id":"P02","owner":"asset_design","status":"pending","whereIds":["main_bird_identity"],"reason":"待实图核验主鸟黑顶黑喉、白颊、灰背、浅黄腹、左翅小白斑及与背景鸟区分。"}},{"id":"P05","expectedResponse":{"id":"P05","owner":"asset_design","status":"pending","whereIds":["woman_costume_c01","neighbor_identity"],"reason":"待实图核验女主人C01灰绿长袖蓝牛仔裤和邻居同一中年男性外观；S02英语短句与猫无对白已在正文补充，不作待验图。"}},{"id":"P09","expectedResponse":{"id":"P09","owner":"asset_design","status":"pending","whereIds":["scene_bird_window","prop_feeder","prop_tray","prop_mat","neighbor_identity","main_bird_identity"],"reason":"待实图核验无中文或仅英文；已核验的 milo_identity、leo_identity 与已提供的 product_coaster_07 不列入。"}}]}'
    # Build the isolated candidate's real receipt and its two prior run IDs.
    for executor in wb.executors.values():
        executor.script = [reply(dict(action='revise', reason='缺少明确返修对象'))] * 2
    with pytest.raises(Halt):
        wb._continuous_adopt(cid, 'asset_design', vid)
    receipts = wb._continuous_record(cid)['cursor']['judgmentReceipts']
    key = '采用决定:' + vid
    attempts = receipts[key]['attempts']
    assert len(attempts) == 2
    attempts[1].update(reply=raw, problems=['批量制作提醒修改中每项须指定 productionNoteResponses'])
    wb._continuous_cursor(cid, judgmentReceipts=receipts)
    with transaction(wb.db_path) as db:
        db.execute("UPDATE continuous_run SET state='failed' WHERE id=?", (cid,))
    before = sum(len(executor.calls) for executor in wb.executors.values())
    with env.db() as db:
        tasks_before = db.execute('SELECT count(*) FROM task').fetchone()[0]
    # Use the same failed-run claim as manual resume, stopping at its persisted order.
    with transaction(wb.db_path) as db:
        wb._claim_resume(db, cid)
    with pytest.raises(UserChange):
        wb._continuous_adopt(cid, 'asset_design', vid)
    cursor = wb._continuous_record(cid)['cursor']
    receipt = cursor['judgmentReceipts'][key]
    assert receipt['runId'] == attempts[1]['actualRunId']
    assert receipt['attempts'] == attempts
    assert sum(len(executor.calls) for executor in wb.executors.values()) == before
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == tasks_before
    order = cursor['nextRepair']
    assert order['assetIds'] == ['neighbor_identity']
    assert order['localEdit'] == dict(field='assets', id='neighbor_identity')
    assert not order.get('pendingReminder')
    expected = json.loads(raw)['reminderEdits']
    assert [item['id'] for item in order['pendingReminders']] == ['P02', 'P05', 'P09']
    assert order['pendingReminders'] == [dict(item, field='productionNoteResponses') for item in expected]


def test_stopped_upstream_judgment_is_detached_once_across_two_advances(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    from workbench.db import transaction
    env = Env(tmp_path)
    case = env.full_episode(segments={'G01': [4000]}, deliver=False)
    wb, eid = env.wb, case['eid']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=NULL WHERE episode_id=? AND stage='publish'", (eid,))
    cid = run_record(env, eid, stage='prompts', progressStage='prompts')
    kind = '空镜场景选图'
    job = wb.create_task(eid, 'plan', kind, discussion_only=True, creation_role='expert',
                         bounded_judgment=dict(kind=kind, materials={}),
                         workspace_revision=env.art(eid, 'plan')['revision'])
    rid = job['runId']
    with transaction(wb.db_path) as db:
        wb._finish(rid, 'stopped', reason='沿用已完成步骤，本轮不再派发', db=db)
        tasks = db.execute('SELECT count(*) FROM task').fetchone()[0]
    wb._continuous_cursor(cid, queue=[rid], runId=rid, judgmentReceipts={
        kind + ':old': dict(attempts=[dict(runId=rid)])})
    # Stop each advance at the next legitimate stage boundary.
    visits = []
    def at_prompts(run):
        cursor = wb._continuous_record(run)['cursor']
        assert cursor['stage'] == 'prompts' and not cursor['queue']
        visits.append(run)
        return False
    monkeypatch.setattr(wb, '_continuous_finish_stages', at_prompts)
    original_execute = wb._continuous_execute
    queues = []
    def execute(run, requested=None):
        queues.append((requested, tuple(wb._continuous_record(run)['cursor']['queue'])))
        return original_execute(run, requested)
    monkeypatch.setattr(wb, '_continuous_execute', execute)
    before = {k: len(v.calls) for k,v in wb.executors.items()}
    for _ in range(2):
        assert wb._advance_continuous(cid)['state'] == 'running'
    assert visits == [cid, cid]
    assert queues == [(None, (rid,)), (None, ())]
    assert before == {k: len(v.calls) for k,v in wb.executors.items()}
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == tasks
        assert db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone()[0] == 'stopped'
