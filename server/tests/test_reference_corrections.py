"""Catalog reuse and scoped corrections: isolated SQLite, tiny images, no API calls."""
from io import BytesIO
import json

import pytest
from PIL import Image

from helpers import Env
from test_continuous_wake import run_record
from workbench import imagechoices, promptdraft, referenceops, revisionreview
from workbench.db import transaction, dumps
from workbench.errors import Rejected
from workbench.storage import sha256_bytes


def fixture(tmp_path):
    env=Env(tmp_path);pid,eid=env.new_episode(spec_overrides=dict(targetDuration='story_driven'))
    env.adopt_story(eid);env.script(eid)
    plan=env.plan86({'G01':[4000,4000],'G02':[5000]})
    for shot in plan['shots']:shot.update(visibleRoles=[],propStates={})
    old=env.image(pid,eid,name='船的旧参考',category='prop')['versionId']
    new=env.image(pid,eid,name='船结构图',category='prop',rgb=(35,60,90))['versionId']
    plan['shots'][0]['startAssetId']=old
    plan['segments'][0]['referenceImages']=[dict(imageId=old,purpose='船结构')]
    vid,_=env.save_adopt(eid,'plan',plan,'plan')
    wb=env.wb
    wb.bind_required_image(eid,old,['S01','S02','S03'],vid,'worksheet','initial','道具结构',None)
    cid=run_record(env,eid)
    return env,eid,cid,vid,plan,old,new


def order(wb,cid,vid,plan,old,new,shots=('S01',),review=None):
    op=dict(action='replace',shots=list(shots),purpose='船结构',reason='此镜改用结构图',**{'from':old,'to':new})
    return wb._continuous_log(cid,'plan','expert_judgment',vid,'只换第一镜的参考图',
        dict(decision='revise',referenceOps=[op],referenceBasis={s['id']:referenceops.shot_basis(s) for s in plan['shots']},
             manuscriptChange=False,segments=['G01'],review=review))


def test_replacement_preserves_other_shots_raw_history_and_resume(tmp_path):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    with env.db() as db:
        original=[tuple(r) for r in db.execute('SELECT * FROM image_choice WHERE episode_id=?',(eid,))]
    oid=order(wb,cid,vid,plan,old,new)
    receipt=referenceops.apply(wb,cid,vid,oid)
    assert referenceops.apply(wb,cid,vid,oid)==receipt
    with env.db() as db:
        assert original==[tuple(r) for r in db.execute('SELECT * FROM image_choice WHERE episode_id=?',(eid,))]
        refs=wb._plan_review_refs(db,eid,plan)
        assert refs[old]['shots']==['S02','S03'] and refs[new]['shots']==['S01']
        assert db.execute("SELECT count(*) FROM ai_decision WHERE json_extract(detail,'$.recordKind')='reference_edit'").fetchone()[0]==1
    prepared=promptdraft.draft(wb,eid,bindings_only=True)['segments']
    first={r['assetVersionId']:r for r in prepared['G01']['refs']}
    assert first[old]['shots']==['S02'] and first[new]['shots']==['S01']
    assert [r['assetVersionId'] for r in prepared['G02']['refs']]==[old]
    # An automatic source trying to rebind the same old image cannot undo the ruling.
    rule=wb._continuous_image_rule(eid,old)
    wb.bind_required_image(eid,old,['S01','S02','S03'],vid,'scene','later','自动场景匹配',rule)
    with env.db() as db:
        assert wb._plan_review_refs(db,eid,plan)[old]['shots']==['S02','S03']
        assert referenceops.input_errors(db,eid,plan,{'G01':dict(refs=[dict(assetVersionId=old,shots=['S01'])])})
        assert not referenceops.input_errors(db,eid,plan,{'G01':dict(refs=[dict(assetVersionId=old,shots=['S02'])])})
    assert len(env.art(eid,'plan')['versions'])==1


def test_release_last_automatic_source_keeps_record_without_wildcard(tmp_path):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    wb.bind_required_image(eid,new,['S01'],vid,'worksheet','once','测试',None)
    current=wb._continuous_image_rule(eid,new)
    wb.bind_required_image(eid,new,[],vid,'worksheet','release','本镜不用',current)
    with env.db() as db:
        raw=next(r for r in imagechoices.raw_requirements(db,eid,include_inactive=True) if r['versionId']==new)
        assert raw['inactive'] and raw['autoBindings']['worksheet']['shotIds']==['S01']
        assert all(r['versionId']!=new for r in imagechoices.requirements(db,eid))
        assert db.execute('SELECT 1 FROM asset_version WHERE id=?',(new,)).fetchone()
    assert all(r['assetVersionId']!=new for e in promptdraft.draft(wb,eid,bindings_only=True)['segments'].values() for r in e['refs'])


def test_director_requirement_and_pause_are_not_overridden(tmp_path):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    with transaction(wb.db_path) as db:
        db.execute("UPDATE required_image_details SET details=json_set(details,'$.selectedBy','user') WHERE choice_id IN (SELECT id FROM image_choice WHERE asset_version_id=?)",(old,))
    oid=order(wb,cid,vid,plan,old,new)
    with pytest.raises(Rejected,match='导演'):referenceops.apply(wb,cid,vid,oid)
    with env.db() as db:assert not db.execute("SELECT 1 FROM ai_decision WHERE json_extract(detail,'$.recordKind')='reference_edit'").fetchone()
    wb.pause_continuous(cid)
    from workbench.continuous import Halt
    with pytest.raises(Halt):referenceops.apply(wb,cid,vid,oid)


def test_constraints_survive_new_version_only_for_unchanged_shots(tmp_path):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    referenceops.apply(wb,cid,vid,order(wb,cid,vid,plan,old,new))
    changed=json.loads(json.dumps(plan));changed['notes']='只更新备注'
    with env.db() as db:
        assert wb._plan_review_refs(db,eid,changed)[new]['shots']==['S01']
        changed['shots'][0]['action']='新的动作和道具需求'
        active,stale=referenceops.decisions(db,eid,changed)
        assert not active and len(stale)==1


@pytest.mark.parametrize("order_has_review", [True, False])
def test_same_manuscript_binding_acceptance_and_stale_receipt(tmp_path,monkeypatch,order_has_review):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    job=wb.submit_review(vid,'first-review');env.drain(job['runId'])
    gate=wb.adoption_gate(vid)
    oid=order(wb,cid,vid,plan,old,new,review=gate['review'] if order_has_review else None)
    referenceops.apply(wb,cid,vid,oid)
    before=wb.adoption_gate(vid)
    assert before['bindingPending'] and not before['adoptable']
    revision=revisionreview.prepare(wb,cid,'plan',vid)
    assert revision[1]['checked']==['G01']
    assert revision[1]['inherited']==['G02']
    seen=[]
    def expert(cid,kind,obj,instruction,materials,validate,**kw):
        seen.append(kind);answer=dict(action='adopt',reason='换绑已落实，另一镜继续沿用原图')
        assert not validate(answer)
        assert materials['bindingExecution']['before'][old]['shots']==['S01']
        assert new in materials['imageIds']
        return answer,'acceptance'
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert)
    issue=next(p for p in wb.delivery_problems(eid,'full')[0] if p.get('kind')=='binding_acceptance')
    assert wb._continuous_delivery_problem(cid,issue)
    assert wb._continuous_delivery_problem(cid,issue)
    accepted=wb.adoption_gate(vid)
    assert accepted['review'] and accepted['revisionAcceptance'] and not accepted['bindingPending']
    with env.db() as db:
        handoff=next(r for r in wb._role_receipts(db,eid) if r['stage']=='plan')
        assert handoff['review'] and handoff['revisionAcceptance']
    assert seen==['返修验收'] and len(env.art(eid,'plan')['versions'])==1
    with env.db() as db:assert db.execute('SELECT count(*) FROM review WHERE version_id=?',(vid,)).fetchone()[0]==1
    # A real change to this shot's inputs invalidates only the relevant acceptance.
    wb.bind_required_image(eid,new,['S01','S02'],vid,'scene','new-scope','用途变化',wb._continuous_image_rule(eid,new))
    assert wb.adoption_gate(vid)['bindingPending']


def catalog_fixture(tmp_path,monkeypatch):
    env=Env(tmp_path);pid,eid=env.new_episode();wb=env.wb
    image=Image.new('RGB',(16,20),(30,60,90));out=BytesIO();image.save(out,format='WEBP',lossless=True);source=out.getvalue()
    path=tmp_path/'catalog.webp';path.write_bytes(source)
    product=dict(code='P1',name='蓝色方枕',path=path.name,sha256=sha256_bytes(source))
    monkeypatch.setattr(wb,'_project_resources',lambda *args:(tmp_path,dict(products=[product],sections=[])))
    env.adopt_story(eid);env.script(eid)
    items=[dict(id='pillow',kind='prop',productCode='P1',roleId='afu',description='取用目录原图',imagePrompt='旧提示词：画抱枕')]
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=items),'products')
    return env,eid,items,product


def test_catalog_reuse_provenance_no_generation_and_late_candidate(tmp_path,monkeypatch):
    env,eid,items,product=catalog_fixture(tmp_path,monkeypatch);wb=env.wb
    cid=run_record(env,eid);need=wb._need(eid,'pillow')
    assert wb._image_need_round(cid,need) is None
    chosen=wb._need(eid,'pillow');master=chosen['adopted_version_id']
    assert chosen['decision']=='reuse' and not chosen['generation_requested'] and env.images.sent==0
    with env.db() as db:
        saved=json.loads(db.execute('SELECT source FROM episode_product WHERE episode_id=?',(eid,)).fetchone()[0])
    assert saved['conversion']['pixelsEqual']
    assert saved['conversion']['originalSha256']!=saved['conversion']['workingSha256']
    wrong=env.image(env.art(eid,'asset_design')['project_id'],eid,name='晚到旧图',category='prop')
    with transaction(wb.db_path) as db:wb._land_asset_need(db,eid,'pillow',wrong)
    assert wb._need(eid,'pillow')['adopted_version_id']==master
    assert wb._need(eid,'pillow')['revision']==chosen['revision']
    assert wb._image_need_round(cid,wb._need(eid,'pillow')) is None
    assert wb._need(eid,'pillow')['adopted_version_id']==master
    # Legacy provenance is checked once, and cannot bless a generated substitute.
    with transaction(wb.db_path) as db:
        db.execute("UPDATE episode_product SET source=json_remove(source,'$.conversion') WHERE episode_id=?",(eid,))
        rebuilt=wb._register_product_reference(db,eid,'P1')
        assert rebuilt['conversion']['pixelsEqual']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE episode_product SET version_id=?,source=json_remove(source,'$.conversion') WHERE episode_id=?",(wrong['versionId'],eid))
    with transaction(wb.db_path) as db:
        with pytest.raises(Rejected,match='画面不一致'):wb._register_product_reference(db,eid,'P1')


def test_product_code_is_exact_and_manual_mode_stays_manual(tmp_path,monkeypatch):
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb
    assert wb._need(eid,'pillow')['adopted_version_id'] is None
    assert not wb.episode_batches(eid)
    from workbench.worksheet import asset_product_code
    assert asset_product_code(dict(description='商品15 / productCode=P1')) is None
    art=env.art(eid,'asset_design')
    bad=wb.save_manual(art['id'],art['adopted_version_id'],dict(assets=[dict(items[0],productCode='missing')]),'bad-product')['versionId']
    with pytest.raises(Rejected,match='商品编号'):wb.adopt(art['id'],bad,art['adopted_version_id'],'bad-adoption')


def test_prop_owner_absent_and_reference_use_reaches_selector(tmp_path,monkeypatch):
    from workbench import worksheetrefs
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    plan=json.loads(json.dumps(plan))
    for shot in plan['shots']:shot.update(visibleRoles=[],propStates={'boat':'完整'})
    plan['segments'][0]['referenceUse']='镜子里只出现小船，船主不出镜'
    rows=[dict(need_key='boat',kind='prop',adopted_version_id=new,decision='reuse',role_id='owner',scene_ids=[],title='小船',description='小船结构'),
          dict(need_key='coat',kind='costume',adopted_version_id=old,decision='reuse',role_id='owner',scene_ids=[],title='船主服装',description='服装图')]
    monkeypatch.setattr(wb,'asset_worksheet',lambda _:dict(rows=rows))
    seen=[]
    def choose(cid,kind,obj,instruction,materials,validate,**kw):
        seen.extend(materials['segments'])
        assert all([c['key'] for c in s['candidates']]==['boat'] for s in materials['segments'])
        answer={'segments':{s['segment']:[] for s in materials['segments']}}
        assert not validate(answer)
        return answer,'basis'
    monkeypatch.setattr(wb,'_continuous_bounded_json',choose)
    worksheetrefs.select(wb,cid,eid,vid,plan,dict(rows=[],roster={}))
    assert seen[0]['referenceUse']=='镜子里只出现小船，船主不出镜'


def test_image_replacement_reuses_finished_selection_after_duplicate_disconnect(tmp_path):
    from test_image_assess import reply
    from workbench import worksheetrefs

    env,eid,cid,vid,_,old,new=fixture(tmp_path)
    wb=env.wb
    env.save_adopt(eid,'asset_design',dict(assets=[dict(id='boat',kind='prop',description='小船结构',imagePrompt='小船')]),'boat-worksheet')
    with transaction(wb.db_path) as db:
        need=db.execute("SELECT id FROM asset_need WHERE episode_id=? AND need_key='boat'",(eid,)).fetchone()
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],new))
    picked=wb._need(eid,'boat')
    wb.adopt_asset_needs(eid,{'boat':dict(versionId=new,revision=picked['revision'])},'adopt-repair',continuous_id=cid)
    from workbench.stressrepairs import adopted
    with env.db() as db:
        base=adopted(db,eid)
        stamp=wb._continuous_user_stamp(db,eid,[])
    wb._continuous_cursor(cid,base=base,userStamp=stamp,pendingUserChange=False,reviewReplacements={old:new})

    shot=dict(id='S01',action='小船靠岸')
    boat=dict(key='boat',shots=['S01'])
    dock=dict(key='dock',shots=['S01'])
    first_segment=dict(segment='G01',strategy='flex',shots=[shot],candidates=[boat,dock],limit=2)
    old_material=dict(segments=[first_segment],referenceDecisions=[],staleReferenceDecisions=[])
    new_material=dict(old_material,segments=[dict(first_segment,candidates=[dock],limit=1)],
                      referenceDecisions=[dict(action='replace',shots=['S01'],**{'from':old,'to':new})])
    prefix=f'{cid}:judgment:采用素材逐段选图:{vid}:'

    def prepare(material, command):
        return wb.create_task(eid,'plan','按既定分镜选图',discussion_only=True,workspace_revision=env.art(eid,'plan')['revision'],
                              bounded_judgment=dict(kind='采用素材逐段选图',materials=material),command_id=prefix+command)['runId']

    completed=prepare(old_material,'completed')
    env.codex.script=[reply(dict(segments={'G01':[boat,dock]}))]
    env.drain(completed)
    interrupted=prepare(new_material,'interrupted')
    with transaction(wb.db_path) as db:
        wb._finish(interrupted,'failed',reason='submission_unknown',diagnostic='原请求结果未知',db=db)
    wb._continuous_cursor(cid,stage='plan',phase='judgment',judgmentKind='采用素材逐段选图',queue=[interrupted],
                          judgmentReceipts={f'采用素材逐段选图:{vid}':dict(attempts=[dict(runId=interrupted)])})

    assert worksheetrefs.retained_selection(wb,cid,eid,vid,new_material)==(dict(segments={'G01':[dock]}),completed)
    changed=dict(new_material,segments=[dict(new_material['segments'][0],shots=[dict(shot,action='小船离岸')])])
    assert worksheetrefs.retained_selection(wb,cid,eid,vid,changed) is None
    before=len(env.codex.calls)
    wb._continuous_execute(cid)
    assert not wb._continuous_record(cid)['cursor']['queue']
    assert all(r.purpose=='expert_rule' for r in env.codex.calls[before:])
    with env.db() as db:
        assert db.execute('SELECT reason FROM run WHERE id=?',(interrupted,)).fetchone()[0]=='submission_unknown'


def test_expert_reuses_catalog_without_editing_or_overwriting_reason(tmp_path,monkeypatch):
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb
    cid=run_record(env,eid)
    need=wb._need(eid,'pillow')
    pid=env.art(eid,'asset_design')['project_id']
    wrong=env.image(pid,eid,name='错误商品图',category='prop')['versionId']
    with transaction(wb.db_path) as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],wrong))
    wb.adopt_asset_needs(eid,{'pillow':dict(versionId=wrong,revision=need['revision'])},'old-selection')
    master=wb.use_project_product(eid,'P1','master')['versionId']
    review=dict(selected={'pillow':wrong},actionProtocol=1,decisions={wrong:dict(action='reuse',versionId=master,reason='取目录原文件，不编辑像素')})
    wb._repair_review_image(cid,eid,review,('pillow',[dict(text='独审建议重画')]))
    assert wb._need(eid,'pillow')['adopted_version_id']==master and env.images.sent==0
    assert wb._need(eid,'pillow')['decision_reason']=='取目录原文件，不编辑像素'
    wb._repair_review_image(cid,eid,review,('pillow',[]))
    assert env.images.sent==0


def test_legacy_product_mapping_is_batched_and_saved(tmp_path,monkeypatch):
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb
    legacy=dict(items[0]);legacy.pop('productCode')
    env.save_adopt(eid,'asset_design',dict(assets=[legacy]),'legacy')
    cid=run_record(env,eid);calls=[]
    def identify(cid,kind,obj,instruction,materials,validate,**kw):
        calls.append(materials)
        answer=dict(pillow=dict(productCode='P1',reason='素材要求对应目录方枕'))
        assert not validate(answer)
        return answer,'basis'
    monkeypatch.setattr(wb,'_continuous_bounded_json',identify)
    for _ in range(2):wb._image_product_links(cid,eid,wb.asset_worksheet(eid)['rows'])
    assert len(calls)==1
    assert wb._image_catalog_reuse(cid,wb._need(eid,'pillow'))
    assert env.images.sent==0
    assert 'productCode' not in wb._continuous_version(env.art(eid,'asset_design')['adopted_version_id'])['assets'][0]


def test_actual_expert_inputs_include_images_and_provenance(tmp_path,monkeypatch):
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb;cid=run_record(env,eid)
    wb._image_catalog_reuse(cid,wb._need(eid,'pillow'))
    master=wb._need(eid,'pillow')['adopted_version_id']
    from test_image_assess import assessment
    material=wb._image_choice_material(eid,[assessment(master)])
    answer,_=wb._continuous_bounded_json(cid,'选图决定','test-choice','reply 按每个 versionId 返回采用决定',material,lambda a: [],stage='asset_design')
    receipt=wb._continuous_record(cid)['cursor']['judgmentReceipts']['选图决定:test-choice']
    manifest=wb.run_manifest(receipt['runId'])['manifest']
    assert any(e.get('binary') for e in manifest['inputs'])
    saved=next(r for r in material['references'] if r['assetVersionId']==master)['productSource']
    assert saved['conversion']['pixelsEqual']
    assert env.codex.calls[-1].images


def test_unassessed_catalog_is_reviewed_once_in_existing_batch(tmp_path,monkeypatch):
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb;cid=run_record(env,eid)
    wb._image_catalog_reuse(cid,wb._need(eid,'pillow'))
    rows=wb.asset_worksheet(eid)['rows'];master=rows[0]['adopted_version_id']
    wb._episode_image_review(cid,eid,rows)
    before=len(env.codex.calls)
    wb._episode_image_review(cid,eid,rows)
    assert len(env.codex.calls)==before
    assert [a['version_id'] for a in wb.image_assessments(eid)]==[master]
    assert env.images.sent==0


def test_image_choice_candidate_scope_correction_and_resume(tmp_path,monkeypatch):
    """Real judgment round trip: candidates are not extra review targets."""
    from workbench.executors.fake import draft,sections
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb;cid=run_record(env,eid)
    wb._image_catalog_reuse(cid,wb._need(eid,'pillow'))
    master=wb._need(eid,'pillow')['adopted_version_id']
    extra=env.image(env.art(eid,'asset_design')['project_id'],eid,name='旧候选',category='prop')['versionId']
    with transaction(wb.db_path) as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(wb._need(eid,'pillow')['id'],extra))
    calls=[]
    def answer(req):
        sec=sections(req.prompt);material=json.loads(sec['judgment_materials'])
        assert material['targetVersionIds']==[master]
        assert extra in {v['versionId'] for v in material['candidates']}
        calls.append(req)
        decisions={master:dict(action='use',reason='采用目录原图')}
        if len(calls)==1:
            decisions[extra]=dict(action='reuse',versionId=master,reason='错误候选换用目录原图')
        else:
            assert '多余编号' in sec['judgment_instruction'] and extra in sec['judgment_instruction']
        return dict(draft(req),kind='discussion',changes=[],directorRequest='',reply=json.dumps(dict(decisions=decisions)))
    original=wb._continuous_bounded_json
    def route(*args,**kwargs):
        env.codex.script=[answer,answer]
        return original(*args,**kwargs)
    monkeypatch.setattr(wb,'_continuous_bounded_json',route)
    rows=wb.asset_worksheet(eid)['rows']
    wb._episode_image_review(cid,eid,rows)
    assert len(calls)==2
    review=wb._continuous_record(cid)['cursor']['episodeImageReview']
    assert review['done'] and set(review['decisions'])=={master}
    assert wb._need(eid,'pillow')['adopted_version_id']==master and env.images.sent==0
    wb._episode_image_review(cid,eid,rows)
    assert len(calls)==2  # A resumed step reuses the accepted receipt.


@pytest.mark.parametrize('wrapped',[False,True])
def test_image_choice_scope_and_existing_constraints(wrapped):
    from workbench.continuous_images import validate_image_choices
    def check(value,targets=('current',),grids=(),protected=()):
        return validate_image_choices(dict(decisions=value) if wrapped else value,
                                      targets,{'current','other'},grids,protected)
    reuse={'current':dict(action='reuse',versionId='other',reason='换用已有图')}
    assert not check(reuse)
    assert check(reuse,grids={'other'})
    assert check(reuse,protected={'current'})
    assert check({'current':dict(action='reuse',versionId='missing',reason='未知图片')})
    assert check({'current':dict(action='reuse',versionId='current',reason='不能换给自己')})
    assert check({'current':dict(action='use',reason='')})
    errors=check({'other':dict(action='use',reason='错误对象')})
    assert '缺少编号：["current"]' in errors[0] and '多余编号：["other"]' in errors[0]
    assert not check({'current':dict(action='use',reason='专家驳回独审返修意见')},protected={'current'})


def test_pure_binding_repair_advances_without_writer_or_new_version(tmp_path,monkeypatch):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    env.drain(wb.submit_review(vid,'first')['runId'])
    gate=wb.adoption_gate(vid);oid=order(wb,cid,vid,plan,old,new,review=gate['review'])
    wb._continuous_cursor(cid,nextRepair=dict(stage='plan',reason='只换图',method='expert',baseVersionId=vid,repairDecision=oid))
    original=wb._continuous_bounded_json
    seen=[]
    def decide(cid,kind,obj,instruction,materials,validate,**kw):
        seen.append(kind)
        if kind=='返修验收':
            answer=dict(action='adopt',reason='本轮换绑已落实')
            assert not validate(answer)
            return answer,'accepted'
        return original(cid,kind,obj,instruction,materials,validate,**kw)
    monkeypatch.setattr(wb,'_continuous_bounded_json',decide)
    monkeypatch.setattr(wb,'_continuous_create',lambda *a,**k:pytest.fail('纯绑定不得派正文写稿'))
    wb._expert_repair_step(cid)
    assert len(env.art(eid,'plan')['versions'])==1
    assert '返修验收' in seen and wb.adoption_gate(vid).get('revisionAcceptance')
    assert not wb._continuous_record(cid)['cursor']['nextRepair']


def test_segment_exclusion_and_later_director_choice(tmp_path):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    answer=dict(referenceOps=[dict(action='replace',shots=['S01'],scope='segment',purpose='本段船结构',reason='旧图整段都会干扰识别',**{'from':'old','to':'new'})])
    ops=referenceops.resolve(answer,{'old':old,'new':new},plan)
    assert ops[0]['shots']==['S01','S02']
    oid=wb._continuous_log(cid,'plan','expert_judgment',vid,'整段换用结构图',dict(decision='revise',referenceOps=ops,
        referenceBasis={s['id']:referenceops.shot_basis(s) for s in plan['shots']},manuscriptChange=False))
    referenceops.apply(wb,cid,vid,oid)
    prepared=promptdraft.draft(wb,eid,bindings_only=True)['segments']
    assert old not in [r['assetVersionId'] for r in prepared['G01']['refs']]
    assert old in [r['assetVersionId'] for r in prepared['G02']['refs']]
    with env.db() as db:
        assert referenceops.input_errors(db,eid,plan,{'G01':dict(refs=[dict(assetVersionId=old)])})
    # A later explicit director requirement has priority over the earlier expert order.
    with transaction(wb.db_path) as db:
        db.execute("UPDATE required_image_details SET details=json_set(details,'$.selectedBy','user') WHERE choice_id IN (SELECT id FROM image_choice WHERE asset_version_id=?)",(old,))
    with env.db() as db:
        active,stale=referenceops.decisions(db,eid,plan)
        assert not active and stale
        assert 'S01' in wb._plan_review_refs(db,eid,plan)[old]['shots']


def test_mixed_revision_acceptance_includes_text_changes_and_bindings(tmp_path,monkeypatch):
    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    env.drain(wb.submit_review(vid,'first')['runId'])
    oid=order(wb,cid,vid,plan,old,new,review=wb.adoption_gate(vid)['review'])
    updated=json.loads(json.dumps(plan));updated['shots'][0]['action']='小船在镜中滑动，结构清楚可见'
    candidate=wb.save_manual(env.art(eid,'plan')['id'],vid,updated,'writer-local-change')['versionId']
    wb._continuous_internal_version(cid,candidate)
    # An available episode candidate is supplied by an actual selection record.
    from workbench.db import new_id
    with transaction(wb.db_path) as db:
        db.execute('INSERT INTO image_choice VALUES(?,?,?,?,?,?)',(new_id(),eid,new,'adopted','[]',wb.clock()))
    def reconcile(cid,kind,obj,instruction,material,validate,**kw):
        keys={c['name']:c['key'] for c in material['candidates']}
        answer=dict(action='revise',manuscriptChange=False,reason='将已指定结构图对齐到改后的第一镜',referenceOps=[
            dict(action='replace',shots=['S01'],purpose='船结构',reason='沿用原换图要求',**{'from':keys['船的旧参考'],'to':keys['船结构图']})])
        assert not validate(answer)
        return answer,'aligned'
    monkeypatch.setattr(wb,'_continuous_bounded_json',reconcile)
    wb._continuous_reference_after_writing(cid,candidate,oid)
    payload,receipt=revisionreview.prepare(wb,cid,'plan',candidate)
    assert payload['before']['G01']['shots'][0]['action']==plan['shots'][0]['action']
    assert payload['after']['G01']['shots'][0]['action']==updated['shots'][0]['action']
    assert payload['manuscriptChanged']==['G01'] and receipt['inherited']==['G02']
    assert payload['bindingExecution']['after'][new]['shots']==['S01']


def test_paused_transaction_does_not_adopt_catalog(tmp_path,monkeypatch):
    env,eid,items,_=catalog_fixture(tmp_path,monkeypatch);wb=env.wb;cid=run_record(env,eid)
    wb.pause_continuous(cid)
    from workbench.errors import Conflict
    with pytest.raises(Conflict,match='暂停'):
        wb.set_asset_need(eid,'pillow',wb._need(eid,'pillow')['revision'],'reuse','paused-reuse',product_code='P1',continuous_id=cid)
    assert wb._need(eid,'pillow')['adopted_version_id'] is None
    assert env.images.sent==0


def test_worksheet_reselects_drifted_and_replaced_segments_despite_unchanged(tmp_path,monkeypatch):
    from workbench import imagechoices, workflow, worksheetrefs
    from workbench.db import dumps, new_id

    env,eid,cid,vid,plan,old,new=fixture(tmp_path);wb=env.wb
    pid=env.art(eid,'plan')['project_id']
    coat=env.image(pid,eid,name='女主人服装',category='prop')['versionId']
    env.save_adopt(eid,'asset_design',dict(assets=[
        dict(id='coat',kind='prop',description='服装',imagePrompt='女主人服装'),
        dict(id='boat',kind='prop',description='小船结构',imagePrompt='小船'),
    ]),'coat-boat-worksheet')
    with transaction(wb.db_path) as db:
        for nk,img_vid in (('coat',coat),('boat',old),('boat',new)):
            need=db.execute('SELECT id FROM asset_need WHERE episode_id=? AND need_key=?',(eid,nk)).fetchone()
            db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)',(need['id'],img_vid))
    wb.adopt_asset_needs(eid,{
        'coat':dict(versionId=coat,revision=wb._need(eid,'coat')['revision']),
        'boat':dict(versionId=old,revision=wb._need(eid,'boat')['revision']),
    },'adopt-v1',continuous_id=cid)

    wb._continuous_bind(cid,coat,['S01'],vid,'worksheet','b-coat','按分镜选用：女主人服装',wb._continuous_image_rule(eid,coat),need_key='coat')
    wb._continuous_bind(cid,old,['S03'],vid,'worksheet','b-old','按分镜选用：船的旧参考',wb._continuous_image_rule(eid,old),need_key='boat')

    # Replace old -> new in worksheet and record image_replacement on v1.
    wb.adopt_asset_needs(eid,{'boat':dict(versionId=new,revision=wb._need(eid,'boat')['revision'])},'adopt-new',continuous_id=cid)
    with transaction(wb.db_path) as db:
        db.execute(
            'INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
            (new_id(),cid,eid,'plan','expert_judgment',new,'换新图',
             dumps(dict(recordKind='image_replacement',
                        operations=[dict(action='replace',shots=['S03'],purpose='船结构',reason='换图',**{'from':old,'to':new})],
                        shotBasis={s['id']:referenceops.shot_basis(s) for s in plan['shots']})),
             wb.clock()),
        )

    plan2=json.loads(json.dumps(plan))
    plan2['shots'][0]['action']='修改后的第一镜动作'
    plan2['shots'][2]['action']='修改后的第三镜动作'
    vid2=wb.save_manual(env.art(eid,'plan')['id'],vid,plan2,'revise-v2')['versionId']
    wb._continuous_internal_version(cid,vid2)
    with transaction(wb.db_path) as db:
        db.execute(
            'INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
            (new_id(),cid,eid,'plan','expert_judgment',vid2,'对齐引用',
             dumps(dict(recordKind='reference_edit',orderId='ord-1',operations=[],
                        shotBasis={s['id']:referenceops.shot_basis(s) for s in plan2['shots']})),
             wb.clock()),
        )

    seen=[]
    def choose(cid,kind,obj,instruction,materials,validate,**kw):
        seen.extend(s['segment'] for s in materials['segments'])
        answer={'segments':{}}
        for seg in materials['segments']:
            keys={c['key']:c['shots'] for c in seg['candidates']}
            if seg['segment']=='G01' and 'coat' in keys:
                answer['segments']['G01']=[dict(key='coat',shots=['S01'])]
            elif seg['segment']=='G02' and 'boat' in keys:
                answer['segments']['G02']=[dict(key='boat',shots=['S03'])]
            else:
                answer['segments'][seg['segment']]=[]
        assert not validate(answer)
        return answer,'basis-v2'
    monkeypatch.setattr(wb,'_continuous_bounded_json',choose)

    token=workflow.binding_candidate.set(dict(episode=eid,version=vid2,base=vid))
    try:
        worksheetrefs.select(wb,cid,eid,vid2,plan2,dict(rows=[],roster={}))
        with env.db() as db:
            rules=imagechoices.requirements(db,eid,plan2)
    finally:
        workflow.binding_candidate.reset(token)
    assert set(seen)=={'G01','G02'}
    vids={r['versionId'] for r in rules}
    assert {coat,new} <= vids
    # Verify no binding_drift remains for either coat or new.
    scoped=[r for r in rules if r['versionId'] in (coat,new)]
    used={r['sha256']:set(r['targetSegments']) for r in scoped}
    _,problems=imagechoices.check_scope(scoped,plan2,'full',{'G01','G02'},used)
    assert not problems


def test_continuous_bind_refreshes_shot_basis_when_shot_content_drifted(tmp_path):
    from workbench import imagechoices, workflow
    env,eid,cid,vid,plan,_,_=fixture(tmp_path);wb=env.wb
    pid=env.art(eid,'plan')['project_id']
    prod_img=env.image(pid,eid,name='商品主图',category='prop')['versionId']
    wb._continuous_bind(cid,prod_img,['S01'],vid,'product:P1','same-basis','商品主图',None)
    plan2=json.loads(json.dumps(plan))
    plan2['shots'][0]['action']='镜头动作已更新，重新绑定须刷新指纹'
    vid2=wb.save_manual(env.art(eid,'plan')['id'],vid,plan2,'revise-product-shot')['versionId']
    wb._continuous_internal_version(cid,vid2)
    token=workflow.binding_candidate.set(dict(episode=eid,version=vid2,base=vid))
    try:
        with env.db() as db:
            expected=next(r for r in imagechoices.requirements(db,eid,plan2) if r['versionId']==prod_img)
        wb._continuous_bind(cid,prod_img,['S01'],vid2,'product:P1','same-basis','商品主图',expected)
        with env.db() as db:
            rules=[r for r in imagechoices.requirements(db,eid,plan2) if r['versionId']==prod_img]
    finally:
        workflow.binding_candidate.reset(token)
    used={r['sha256']:{'G01'} for r in rules}
    _,problems=imagechoices.check_scope(rules,plan2,'full',{'G01','G02'},used)
    assert not problems


def test_required_image_rejected_does_not_dispatch_plan_rewrite(tmp_path,monkeypatch):
    env,eid,cid,vid,_,_,_=fixture(tmp_path);wb=env.wb
    wb._continuous_cursor(cid,stage='plan',phase='draft',queue=[],nextRepair=None)
    monkeypatch.setattr(wb,'_continuous_execute',lambda *_a,**_kw: (_ for _ in ()).throw(Rejected('请在素材页确认必用图的目标段：女主人服装')))
    record=wb._run_continuous(cid)
    assert record['state']=='failed'
    assert '未派发改稿' in record['reason']
    assert record['cursor'].get('nextRepair') is None
    assert not record['cursor'].get('queue')


def test_legacy_misdispatched_required_image_plan_rewrite_is_cancelled_on_resume(tmp_path):
    env,eid,cid,vid,_,_,_=fixture(tmp_path);wb=env.wb
    rid=wb.create_task(
        eid,'plan','只修复被指出的字段或引用。具体问题：请在素材页确认必用图的目标段：女主人服装',
        base_version_id=vid,workspace_revision=env.art(eid,'plan')['revision'],
        command_id='legacy-misdispatched-plan-rewrite',
    )['runId']
    with transaction(wb.db_path) as db:
        wb._finish(rid,'failed',reason='服务重启时中断',db=db)
    wb._continuous_cursor(cid,stage='plan',phase='draft',queue=[rid],runId=rid)
    before=len(env.codex.calls)
    wb._continuous_execute(cid)
    assert len(env.codex.calls)==before
    assert not wb._continuous_record(cid)['cursor']['queue']
