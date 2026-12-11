"""V1.1: exercise the original multi-owner shape without reading any episode data."""
import copy
import json

import pytest
from workbench import localrevision as lr, productionnotes as pn, noteitems, planwriting
from workbench.db import transaction, dumps, new_id
from test_image_assess import fixture
from test_continuous_wake import run_record


def responsibilities(report):
    def item(n, owner, reason):
        local = owner == 'asset_design'
        return dict(id='P0'+str(n), reportVersionId=report, owner=owner,
                    status='pending' if local else 'assigned',
                    whereIds=['bell'] if local else [], reason=reason)
    return [
        item(1,'asset_design','固定踏台、通路'), item(1,'plan','推压、脱离、绕行'),
        item(2,'plan','停机、压印'), item(3,'asset_design','泥壳'),
        item(3,'plan','喷嚏、软塌'), item(4,'asset_design','老师外观'),
        item(4,'plan','视线反应'), item(4,'prompts','英语对白')]


def sample(tmp_path):
    env,eid,_=fixture(tmp_path)
    wb=env.wb
    env.initial_requests = list(env.codex.calls)
    notes=[dict(id='P0'+str(n),note=t,sceneIds=['场01']) for n,t in enumerate(
        ['踏台及绕行','开场','泥壳','老师与对白'],1)]
    report,_=env.save_adopt(eid,'stress',dict(retelling='演示',scope='本集',diagnosis='成立',
        issues=[],options=[],productionNotes=notes),'report')
    rows=responsibilities(report)
    art=env.art(eid,'asset_design')
    old=art['adopted_version_id']
    base=wb.save_manual(art['id'],old,{lr.NOTES:rows},'first')['versionId']
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design')
    patch=dict(rows[0],reason='只核对支撑与通路')
    patch.pop('reportVersionId')
    scope=dict(field=lr.NOTES,id='P01',whereIds=['bell'],expectedResponse=patch)
    return env,eid,base,cid,scope,rows


def test_mixed_handoff_material_local_write_and_replay(tmp_path):
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    before=wb._continuous_version(base)
    art=env.art(eid,'asset_design')
    with env.db() as db:
        basis=pn.context(db,eid)
        assert not pn.check('asset_design',before,basis)
        data,_=lr.material(wb,db,art,scope,before)
        assert [r['owner'] for r in data['responses']]==['asset_design','plan']
        packet=pn.asset_ruling_material(dict(productionNotes=basis['notes']),before,basis)
        assert [n['id'] for n in packet['productionNotes']]==['P01','P03','P04']
    saved=lr.register_confirmed(wb,cid,art,base,[scope])
    after=wb._continuous_version(saved)
    assert after==dict(before,productionNoteResponses=[dict(rows[0],reason='只核对支撑与通路'),*rows[1:]])
    assert wb._continuous_version(base)==before
    assert lr.register_confirmed(wb,cid,art,base,[scope])==saved
    assert lr.register_confirmed(wb,cid,art,saved,[scope])==saved
    assert env.codex.calls == env.initial_requests


def damaged(tmp_path):
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    before=wb._continuous_version(base)
    patch=dict(rows[0],reason='只核对支撑与通路')
    doc=dict(before,productionNoteResponses=[patch,patch,*rows[2:]])
    art=env.art(eid,'asset_design')
    with transaction(wb.db_path) as db:
        db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
            (new_id(),cid,eid,'asset_design','expert_judgment',base,'只改待验项',
             dumps(dict(decision='revise',localEdit=scope)),wb.clock()))
        vid=wb._new_version(db,art['id'],base,'combined',doc,note='按专家裁决登记制作提醒',
                            same_edition=True,continuous_id=cid)
    return env,eid,vid,cid,doc,rows,patch


def test_overwritten_candidate_recovers_only_proven_pending_work(tmp_path):
    env,eid,vid,cid,doc,rows,patch=damaged(tmp_path)
    wb=env.wb
    for _ in range(2):
        with env.db() as db:
            result=pn.effective_design(db,eid,vid,doc)
            assert result==dict(doc,productionNoteResponses=[patch,*rows[1:]])
            assert result[lr.NOTES][1]['status']=='assigned'
            assert db.total_changes==0
    assert wb._continuous_version(vid)==doc and env.codex.calls == env.initial_requests
    with transaction(wb.db_path) as db:
        db.execute("UPDATE ai_decision SET reverted_at=? WHERE continuous_id=? AND stage='asset_design'",(wb.clock(),cid))
        assert pn.effective_design(db,eid,vid,doc)[lr.NOTES]==[patch,*rows[2:]]


def test_pending_same_card_and_downstream_are_independent(tmp_path):
    env,eid,vid,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    second=dict(rows[0],reason='左侧绕行通路')
    doc=wb._continuous_version(vid)
    doc[lr.NOTES].extend([second,copy.deepcopy(second)])
    with transaction(wb.db_path) as db:
        basis=pn.context(db,eid)
        checks=pn.image_checks(db,eid,doc,basis['notes'],basis['equivalentNoteReports'])
        assert len(checks)==4 and len({c['signature'] for c in checks})==4
        db.execute('INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)',
            (new_id(),cid,eid,'assets','fill_observation',checks[0]['signature'],'静态图无法证明运动',
             dumps(dict(recordKind='image_note_disposition',limitation='静态',usage='保留动作')),wb.clock()))
        again=pn.image_checks(db,eid,doc,basis['notes'],basis['equivalentNoteReports'])
        assert again[0]['resolved'] and not again[0]['verified'] and not again[-1]['resolved']
        basis['stages']['asset_design']=dict(doc,productionNoteResponses=[dict(rows[0],status='applied'),*rows[1:],second])
        result=pn.coverage_status('plan',{},basis)
        assert 'P01' not in result['applied'] and result['owners']['P01']=='plan'
    assert env.codex.calls == env.initial_requests


def test_distinct_batched_results_preserve_downstream():
    first=dict(id='P01',owner='plan',status='applied',whereIds=['S01'],reason='推压')
    pending=dict(first,status='pending',whereIds=['S02'],reason='待核')
    handoff=dict(first,owner='prompts',status='reassign',whereIds=[],reason='继承对白')
    assert planwriting._merge_production_note_responses([first,pending,handoff,pending])==[first,pending,handoff]
    assert noteitems.distinct([dict(first,reportVersionId='old'),first,dict(first)])==[dict(first,reportVersionId='old'),first]


@pytest.mark.parametrize('fault',['unchanged','body','sibling'])
def test_registration_readback_rolls_back_wrong_write_and_can_resume(tmp_path,monkeypatch,fault):
    from workbench.errors import Conflict
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    art=env.art(eid,'asset_design')
    original=wb._new_version
    def faulty(db,aid,parent,origin,content,**options):
        if fault=='unchanged':
            return parent
        if fault=='body':
            content['notes']='意外改写正文'
        else:
            content[lr.NOTES][1]['reason']='越界改动另一份分工'
        return original(db,aid,parent,origin,content,**options)
    with monkeypatch.context() as m:
        m.setattr(wb,'_new_version',faulty)
        with pytest.raises(Conflict,match='未按预期保存.*差异字段'):
            lr.register_confirmed(wb,cid,art,base,[scope])
    assert env.art(eid,'asset_design')==art
    saved=lr.register_confirmed(wb,cid,art,base,[scope])
    assert saved!=base and wb._continuous_version(saved)[lr.NOTES][1:]==rows[1:]
    assert lr.register_confirmed(wb,cid,art,base,[scope])==saved
    assert len(env.art(eid,'asset_design')['versions'])==len(art['versions'])+1
    assert env.codex.calls==env.initial_requests


def test_late_decision_blocks_stale_registration(tmp_path):
    from workbench.errors import Conflict
    env,eid,base,cid,scope,_=sample(tmp_path)
    wb=env.wb
    art=env.art(eid,'asset_design')
    with env.db() as db:
        basis=lr.registration_basis(db,eid,'asset_design')
    wb.add_decision(eid,'门铃改放在右侧','asset_design','episode',[],'late')
    with pytest.raises(Conflict,match='导演决定或制作要求已更新'):
        lr.register_confirmed(wb,cid,art,base,[scope],expected_basis=basis)
    assert env.art(eid,'asset_design')['versions']==art['versions']
    assert env.codex.calls==env.initial_requests


def test_old_duplicate_order_resumes_candidate_without_repairing_body(tmp_path):
    from test_image_assess import reply
    env,eid,vid,cid,doc,rows,patch=damaged(tmp_path)
    wb=env.wb
    before=env.art(eid,'asset_design')
    wb._continuous_cursor(cid,nextRepair=dict(stage='asset_design',noteKey='P01',
        reason='制作提醒 P01 回应重复',baseVersionId=vid,method='guided'))
    env.codex.script=[reply(dict(action='adopt',reason='清单可用'))]
    wb._expert_repair_step(cid)
    wb._expert_repair_step(cid)
    assert wb._continuous_record(cid)['cursor']['nextRepair'] is None
    after=env.art(eid,'asset_design')
    assert after['adopted_version_id']==vid and len(before['versions'])==len(after['versions'])
    with env.db() as db:
        assert pn.context(db,eid)['stages']['asset_design'][lr.NOTES]==[patch,*rows[1:]]
    assert wb._continuous_version(vid)==doc
    assert len(env.codex.calls)==len(env.initial_requests)+1


def test_unsent_legacy_form_resumes_locally_before_normal_candidate_decision(tmp_path):
    from workbench.continuous import UserChange
    from test_image_assess import reply
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    job=wb.create_task(eid,'asset_design','旧局部登记',base_version_id=base,
                       local_edit=scope,command_id='legacy-form')
    rid=job['runId']
    wb._continuous_cursor(cid,queue=[rid],ownedRuns=[rid])
    with pytest.raises(UserChange):
        wb._continuous_execute(cid)
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone()[0]=='stopped'
    cursor=wb._continuous_record(cid)['cursor']
    assert not cursor['queue'] and cursor['nextRepair']['localEdit']==scope
    assert env.codex.calls==env.initial_requests
    env.codex.script=[reply(dict(action='adopt',reason='清单可用'))]
    wb._expert_repair_step(cid)
    wb._expert_repair_step(cid)
    vid=env.art(eid,'asset_design')['adopted_version_id']
    assert wb._continuous_version(vid)[lr.NOTES]==[dict(rows[0],reason='只核对支撑与通路'),*rows[1:]]
    assert len(env.codex.calls)==len(env.initial_requests)+1


def test_mixed_scene_decisions_keep_08_location_and_09_expression_separate(tmp_path):
    from test_plan_scene_review import _make_two_scene_episode
    from test_revision_review import discussion
    env,_,eid,base,_,_,_= _make_two_scene_episode(tmp_path)
    wb=env.wb
    env.save_adopt(eid,'stress',dict(retelling='演示',scope='本集',diagnosis='成立',issues=[],options=[],
        productionNotes=[dict(id='P02',note='红球动作与对白',sceneIds=['SC01','SC02'])]),'mixed-report')
    cid=run_record(env,eid,stage='plan')
    def verdict(req):
        if '分场 SC01' in req.prompt:
            assert 'MARKER_SC02_' not in req.prompt
            response=dict(id='P02',owner='plan',status='applied',whereIds=['SC01-S01_S01'],reason='举起球')
        else:
            assert '分场 SC02' in req.prompt and 'MARKER_SC01_' not in req.prompt
            response=dict(id='P02',owner='prompts',status='reassign',whereIds=[],reason='保留英文对白')
        return discussion(req,mode='record',reason=response['reason'],whereIds=response['whereIds'],response=response)
    calls=len(env.codex.calls)
    env.codex.script=[verdict,verdict]
    saved=lr.route_note(wb,cid,'plan',base,'P02','核对红球动作与对白')
    rows=wb._continuous_version(saved)[lr.NOTES]
    applied,forwarded=[r for r in rows if r['id']=='P02']
    assert applied['owner']=='plan' and applied['whereIds']==['SC01-S01_S01'] and applied['reason']=='举起球'
    assert forwarded['owner']=='prompts' and forwarded['sceneIds']==['SC02'] and forwarded['reason']=='保留英文对白'
    assert len(env.codex.calls)==calls+2 and not env.images.sent


def test_reordering_siblings_and_adding_a_new_owner_have_different_impacts(tmp_path):
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    old=wb._continuous_version(base)
    class Adopted:
        def _adopted_content(self,db,eid,stage):
            return {'present':True}
    assert lr.impacts(Adopted(),None,eid,'asset_design',old,dict(old,productionNoteResponses=rows[::-1]))==[]
    new=dict(old,productionNoteResponses=[dict(rows[1],owner='prompts'),*rows])
    assert [item['target'] for item in lr.impacts(Adopted(),None,eid,'asset_design',old,new)]==['prompts:note:P01']


def test_unchanged_failed_write_is_not_redispatched_in_continuous_loop(tmp_path,monkeypatch):
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    expected=dict(stage='asset_design',localEdit=scope,reason='只登记具体待验关系',baseVersionId=base)
    wb._continuous_cursor(cid,nextRepair=expected)
    before=env.art(eid,'asset_design')
    writes=[]
    def unchanged(db,aid,parent,origin,content,**options):
        writes.append(parent)
        return parent
    with monkeypatch.context() as m:
        m.setattr(wb,'_new_version',unchanged)
        wb._advance_continuous(cid)
    current=wb._continuous_record(cid)
    assert current['state']=='failed' and '未按预期保存' in current['reason']
    assert current['cursor']['nextRepair']==expected and writes==[base]
    assert env.art(eid,'asset_design')==before and env.codex.calls==env.initial_requests
    assert not env.images.sent
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid)
    wb._expert_repair_step(cid)
    saved=env.art(eid,'asset_design')['adopted_version_id']
    assert wb._continuous_version(saved)[lr.NOTES]==[dict(rows[0],reason='只核对支撑与通路'),*rows[1:]]
    assert not wb._continuous_record(cid)['cursor'].get('nextRepair')
    assert env.codex.calls==env.initial_requests


def test_reference_order_and_confirmed_handoff_never_create_a_form_writer(tmp_path,monkeypatch):
    from workbench.continuous import UserChange
    from test_reference_corrections import fixture as reference_fixture, order
    env,eid,cid,vid,plan,old,new=reference_fixture(tmp_path)
    wb=env.wb
    env.save_adopt(eid,'stress',dict(retelling='乘船',scope='本集',diagnosis='成立',issues=[],options=[],
        productionNotes=[dict(id='P01',note='船的结构与表达',sceneIds=['场01'])]),'handoff-report')
    wb._continuous_cursor(cid,stage='plan')
    try:
        wb._continuous_checkpoint(cid)
    except UserChange:
        wb._continuous_checkpoint(cid)
    env.drain(wb.submit_review(vid,'first')['runId'])
    oid=order(wb,cid,vid,plan,old,new,review=wb.adoption_gate(vid)['review'])
    response=dict(id='P01',owner='prompts',status='reassign',reason='提示词沿用实际船图',whereIds=[])
    edit=dict(field=lr.NOTES,id='P01',expectedResponse=response)
    wb._continuous_cursor(cid,nextRepair=dict(stage='plan',reason='换图并保留交接',method='expert',
                                baseVersionId=vid,repairDecision=oid,pendingReminder=edit))
    decisions=[]
    def accept(cid,kind,obj,instruction,materials,validate,**kw):
        decisions.append(kind)
        assert kind=='返修验收'
        answer=dict(action='adopt',reason='换图已落实')
        assert not validate(answer)
        return answer,'accepted'
    monkeypatch.setattr(wb,'_continuous_bounded_json',accept)
    monkeypatch.setattr(wb,'_continuous_create',lambda *a,**k:pytest.fail('纯换绑与登记不得派正文写稿'))
    wb._expert_repair_step(cid)
    latest=env.art(eid,'plan')['adopted_version_id']
    doc=wb._continuous_version(latest)
    assert doc['shots']==plan['shots'] and doc[lr.NOTES][0]['reason']==response['reason']
    assert decisions==['返修验收'] and not wb._continuous_record(cid)['cursor']['nextRepair']
    with env.db() as db:
        refs=wb._plan_review_refs(db,eid,doc)
        assert refs[old]['shots']==['S02','S03'] and refs[new]['shots']==['S01']


def test_late_decision_during_legacy_expert_lookup_is_not_overwritten(tmp_path,monkeypatch):
    from workbench.continuous import UserChange
    from workbench.errors import Conflict
    env,eid,base,cid,scope,rows=sample(tmp_path)
    wb=env.wb
    before=env.art(eid,'asset_design')
    def decide(cid,kind,obj,instruction,data,validate,**kw):
        answer=dict(mode='record',whereIds=['bell'],reason='把门铃位置交给实图核对',response=scope['expectedResponse'])
        assert not validate(answer)
        wb.add_decision(eid,'改变门铃所在的墙面','asset_design','episode',[],'during-lookup')
        # Even if concurrent reconciliation has consumed the generic change flag,
        # the judgment must still match the requirements it actually received.
        try:
            wb._continuous_checkpoint(cid)
        except UserChange:
            wb._continuous_checkpoint(cid)
        return answer,'stale-judgment'
    monkeypatch.setattr(wb,'_continuous_bounded_json',decide)
    with pytest.raises(Conflict,match='导演决定或制作要求已更新'):
        lr.route_note(wb,cid,'asset_design',base,'P01','核对门铃支撑')
    assert env.art(eid,'asset_design')['versions']==before['versions']
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM ai_decision WHERE continuous_id=? AND kind='expert_judgment'",(cid,)).fetchone()
    assert env.codex.calls==env.initial_requests and not env.images.sent
