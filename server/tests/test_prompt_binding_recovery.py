"""09 binding recovery on temporary episodes, with no live service or model."""
from copy import deepcopy
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from workbench import promptbindings, promptdraft, workflow
from workbench.errors import PromptBindingRequired


def episode(tmp_path, *, removed=False, working=False):
    env = Env(tmp_path)
    case = env.full_episode(segments={'G01':[6000], 'G02':[3000,3000]}, deliver=False)
    wb, eid, image = env.wb, case['eid'], case['img']['versionId']
    plan = case['plan']
    for shot in plan['shots']:
        shot.update(visibleRoles=[],propStates={})
    base,_ = env.save_adopt(eid,'plan',plan,'prepared-board')
    wb.bind_required_image(eid,image,['S01','S02'],base,'material','first','开门参考',None)
    content = wb._continuous_version(case['prompts'])
    for sid,shot in [('G01','S01'),('G02','S02')]:
        content['segments'][sid]['refs'][0]['shots']=[shot]
    pv,_ = env.save_adopt(eid,'prompts',content,'prepared-prompt')
    revised = deepcopy(plan)
    revised['shots'][1]['action']='停在门前'
    if removed:revised['shots'][1]['id']='S04'
    revised['shots'][2]['action']=plan['shots'][1]['action']
    if working:
        vid=wb.save_manual(env.art(eid,'plan')['id'],base,revised,'candidate-board')['versionId']
    else:
        vid,_=env.save_adopt(eid,'plan',revised,'move-action')
    env.drain(wb.submit_review(vid,'first-review')['runId'])
    # This episode is actively writing 09. The generic seed also includes a published 10.
    with env.db() as db:
        db.execute("UPDATE artifact SET adopted_version_id=NULL WHERE episode_id=? AND stage='publish'",(eid,))
    cid=run_record(env,eid)
    return env,eid,cid,base,vid,pv,image


def expert(calls, image):
    def answer(cid,kind,obj,instruction,data,validate,**kw):
        calls.append(kind)
        if kind=='提示词必用图绑定核对':
            assert {s['segment'] for s in data['shots']}=={'G02'} and image in data['imageIds']
            key=data['reference']
            result=dict(action='revise',manuscriptChange=False,reason='原动作移至第三镜',referenceOps=[
                dict(action='remove',shots=['S02'],purpose='开门',reason='此镜改为停步',**{'from':key}),
                dict(action='add',shots=['S03'],to=key,purpose='开门',reason='第三镜开门')])
        elif kind=='未匹配必用图裁决':
            item,=data['images']
            assert set(item['candidateShotIds'])=={'S03','S04'}
            result=dict(resolutions=[dict(versionId=item['code'],action='bind_shots',shots=['S03'],reason='沿用原段开门图')])
        elif kind=='当前段引用验收':
            assert data['requested']==['G02'] and kw['stage']=='prompts'
            result=dict(accepted=True,reason='第二段开门镜头使用指定的图')
        else:
            assert kind=='返修验收' and data['requested']==['G02']
            result=dict(action='adopt',reason='已核对第二段开门镜头的实际引用')
        assert not validate(result)
        return result,kind
    return answer


@pytest.mark.parametrize('removed',[False,True])
def test_existing_prompt_resumes_with_only_shot_binding_patched(tmp_path,monkeypatch,removed):
    env,eid,cid,_,vid,pv,image=episode(tmp_path,removed=removed)
    wb=env.wb
    if not removed:
        wb._continuous_cursor(cid,stage='prompts')
        old = wb._continuous_version(pv)
        calls = {k:len(v.calls) for k,v in wb.executors.items()}
        with env.db() as db:
            tasks = db.execute('SELECT count(*) FROM task').fetchone()[0]
        for _ in range(2):
            assert wb.draft_prompts(eid)['segments']['G02']['refs'][0]['shots'] == ['S02']
            assert wb._continuous_reference_gaps(eid,old,cid=cid) == {}
        with env.db() as db:
            assert db.execute('SELECT count(*) FROM task').fetchone()[0] == tasks
        assert calls == {k:len(v.calls) for k,v in wb.executors.items()}
        return
    with pytest.raises(PromptBindingRequired) as manual:
        wb.draft_prompts(eid)
    assert manual.value.plan_version==vid and manual.value.detail[0]['versionId']==image
    calls=[]
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert(calls,image))
    monkeypatch.setattr(wb,'_continuous_create',lambda *a,**kw: pytest.fail('纯换绑派发了写稿'))
    old=wb._continuous_version(pv)
    wb._set_prompt_candidate(cid,pv)
    count=env.images.sent
    gaps=wb._continuous_reference_gaps(eid,old,cid=cid)
    assert set(gaps)=={'G02'}
    updated,remaining=promptbindings.sync_shot_scopes(wb,cid,eid,pv,gaps)
    assert not remaining
    new=wb._continuous_version(updated)
    assert new['segments']['G01']==old['segments']['G01']
    assert new['segments']['G02']['refs'][0]['shots']==['S03']
    assert new['segments']['G02']['txt']==old['segments']['G02']['txt']
    assert not wb._continuous_reference_gaps(eid,new,cid=cid)
    gate=wb.adoption_gate(vid)
    assert not gate['bindingPending'] and gate['revisionAcceptance']['inherited']==['G01']
    assert len(calls)==2 and env.images.sent==count and wb._continuous_record(cid)['state']=='running'


def test_pending_writer_retries_original_segment_after_binding_acceptance(tmp_path,monkeypatch):
    env,eid,cid,_,vid,pv,image=episode(tmp_path)
    wb=env.wb
    calls=[]
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert(calls,image))
    sent=[]
    monkeypatch.setattr(wb,'_continuous_execute',lambda cid,rid: sent.append(rid))
    job=wb._continuous_create(cid,'prompts','只改第二段声音',base=pv,prompt_segments=['G02'])
    manifest=wb.run_manifest(job['runId'])['manifest']
    assert sent==[job['runId']] and manifest['promptSegments']==['G02']
    assert not wb.adoption_gate(vid)['bindingPending'] and calls==[]


def test_pending_board_uses_its_own_scope_without_adopting_it(tmp_path,monkeypatch):
    env,eid,cid,base,vid,pv,image=episode(tmp_path,working=True)
    wb=env.wb
    calls=[]
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert(calls,image))
    token=workflow.binding_candidate.set(dict(episode=eid,base=base,version=vid))
    try:
        with pytest.raises(PromptBindingRequired) as err:
            promptdraft.draft(wb,eid,bindings_only=True)
        bound=promptbindings.repair_scaffold(wb,cid,eid,err.value)
        assert bound['segments']['G02']['refs'][0]['shots']==['S03']
    finally:
        workflow.binding_candidate.reset(token)
    assert env.art(eid,'plan')['adopted_version_id']==base and len(calls)==1


@pytest.mark.parametrize('mode',['fresh','saved','wrong_image','wrong_shot'])
def test_required_image_check_normalizes_the_experts_reply(tmp_path,monkeypatch,mode):
    from test_image_assess import reply
    from workbench import deliverybindings
    from workbench.continuous import Halt

    env,eid,cid,base,vid,_,image=episode(tmp_path,working=True)
    wb=env.wb
    wb.save_episode_expert(eid,'codex')
    raw=dict(action='add',scope='shots',shots=['S02'],to=image,purpose='开门参考',
             reason='核对后仍保留原镜引用')
    count=len(env.codex.calls)
    token=workflow.binding_candidate.set(dict(episode=eid,base=base,version=vid))
    try:
        with pytest.raises(PromptBindingRequired) as err:
            promptdraft.draft(wb,eid,bindings_only=True,segments=['G02'])
        assert err.value.detail[0]['shotIds']==['S02']
        args=(wb,cid,eid,err.value)
        if mode=='saved':
            env.codex.script=[reply(raw),reply(raw)]
            with monkeypatch.context() as old:
                old.setattr(deliverybindings,'_normalize_reference_reply',lambda answer,_:answer)
                with pytest.raises(Halt):
                    promptbindings.repair_scaffold(*args,segments=['G02'])
            assert len(env.codex.calls)==count+2
            with env.db() as db:
                # The prior automatic retries have expired, as on the existing failed task.
                db.execute("UPDATE continuous_run SET state='failed' WHERE id=?",(cid,))
                assert wb._claim_resume(db,cid)
            env.codex.script=[lambda req:pytest.fail('已有可整理的回包却发起了新请求')]
            expected=count+2
        elif mode in ('wrong_image','wrong_shot'):
            invalid=dict(raw,to='unknown-image') if mode=='wrong_image' else dict(raw,shots=['S01'])
            env.codex.script=[reply(invalid),reply(raw)]
            expected=count+2
        else:
            env.codex.script=[reply(raw)]
            expected=count+1

        corrected=promptbindings.repair_scaffold(*args,segments=['G02'])
        assert corrected['segments']['G02']['refs'][0]['shots']==['S02']
        assert len(env.codex.calls)==expected
        key=f'提示词必用图绑定核对:{vid}:{image}'
        receipt=wb._continuous_record(cid)['cursor']['judgmentReceipts'][key]
        assert json.loads(receipt['attempts'][-1]['reply'])==raw
        op,=receipt['result']['referenceOps']
        assert op['to'].startswith('I') and op['shots']==raw['shots'] and op['reason']==raw['reason']
        if mode=='saved':
            assert receipt['decisionSource']=='normalized_reply'
        if mode in ('wrong_image','wrong_shot'):
            assert receipt['attempts'][0]['problems']
    finally:
        workflow.binding_candidate.reset(token)
    assert env.art(eid,'plan')['adopted_version_id']==base


@pytest.mark.parametrize('pause_at',['未匹配必用图裁决','当前段引用验收'])
def test_pause_during_binding_recovery_resumes_original_prompt_order(tmp_path,monkeypatch,pause_at):
    from workbench.continuous import Halt, RunWait
    from workbench.db import transaction
    env,eid,cid,_,vid,pv,image=episode(tmp_path,removed=True)
    wb=env.wb
    order=dict(stage='prompts',reason='只改第二段声音',method='patch',segments=['G02'],baseVersionId=pv)
    wb._continuous_cursor(cid,nextRepair=order)
    def tasks():
        with env.db() as db:
            return {r['id']: (r['stage'], r['goal']) for r in db.execute('SELECT id,stage,goal FROM task WHERE episode_id=?',(eid,))}
    before = tasks()
    # The old S02 belonged to G02. A G01-only request must stay usable immediately.
    assert set(promptdraft.draft(wb,eid,bindings_only=True,segments=['G01'])['segments']) == {'G01'}
    calls=[]
    answer=expert(calls,image)
    def pause(run,kind,*args,**kw):
        if kind==pause_at:
            wb.pause_continuous(cid)
            wb._continuous_checkpoint(cid)
        return answer(run,kind,*args,**kw)
    monkeypatch.setattr(wb,'_continuous_bounded_json',pause)
    with pytest.raises(Halt):
        wb._expert_repair_step(cid)
    assert tasks() == before
    stopped=wb._continuous_record(cid)
    assert stopped['state']=='paused' and stopped['cursor']['nextRepair']==order
    assert stopped['cursor']['promptBindingRecovery']['order']==order
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert(calls,image))
    sent=[]
    def reach_writer(cid,rid):
        sent.append(wb.run_manifest(rid)['manifest'])
        raise RunWait()
    monkeypatch.setattr(wb,'_continuous_execute',reach_writer)
    with transaction(wb.db_path) as db:
        wb._claim_resume(db,cid)
    wb._run_continuous(cid)
    assert len(sent)==1 and sent[0]['promptSegments']==['G02'] and sent[0]['baseVersionId']==pv
    assert not wb.adoption_gate(vid)['bindingPending']
    assert wb._continuous_record(cid)['cursor']['nextRepair'] is None
    new_tasks = [task for key,task in tasks().items() if key not in before]
    assert len(new_tasks) == 1
    assert new_tasks[0][0] == 'prompts' and new_tasks[0][1].startswith(order['reason'])
    assert env.art(eid,'plan')['adopted_version_id'] == vid
    assert calls==['未匹配必用图裁决','当前段引用验收']


def test_finishing_adopts_corrected_binding_without_writer(tmp_path,monkeypatch):
    env,eid,cid,_,plan,pv,image=episode(tmp_path,removed=True)
    wb=env.wb
    calls=[]
    monkeypatch.setattr(wb,'_continuous_bounded_json',expert(calls,image))
    monkeypatch.setattr(wb,'_continuous_create',lambda *a,**kw: pytest.fail('仅修绑定时派发了写稿'))
    wb._continuous_cursor(cid,finishingReceipt=dict(worksheetRefs=1,plan=plan,prompts=pv))
    count=env.images.sent
    assert wb._continuous_finish_stages(cid)
    new=env.art(eid,'prompts')['adopted_version_id']
    old=wb._continuous_version(pv)['segments']
    result=wb._continuous_version(new)['segments']
    assert new!=pv and result['G01']==old['G01']
    assert result['G02']['txt']==old['G02']['txt'] and result['G02']['refs'][0]['shots']==['S03']
    assert wb._continuous_finish_stages(cid) and env.art(eid,'prompts')['adopted_version_id']==new
    assert len(calls)==2 and env.images.sent==count


def test_director_required_grid_conflict_keeps_original_prompt_order(tmp_path,monkeypatch):
    env=Env(tmp_path)
    case=env.full_episode(segments={'G01':[6000],'G02':[6000]},deliver=False)
    wb,eid=env.wb,case['eid']
    grid=env.image(case['pid'],eid,name='第二段九宫格',grid=True,rgb=(10,40,60))['versionId']
    wb.mark_image(eid,grid,'required',requirement=dict(targetSegments=['G02'],reason='导演指定的第二段参考'))
    cid=run_record(env,eid)
    order=dict(stage='prompts',method='patch',reason='修第二段声音',segments=['G02'],baseVersionId=case['prompts'])
    wb._continuous_cursor(cid,nextRepair=order)
    with pytest.raises(PromptBindingRequired) as err:
        wb.draft_prompts(eid)
    assert err.value.detail[0]['kind']=='binding_strategy'
    before=env.art(eid,'plan')
    corrected=promptbindings.check_current(wb,cid,eid,segments=['G02'])
    assert list(corrected['segments'])==['G02']
    assert [r['assetVersionId'] for r in corrected['segments']['G02']['refs']]==[grid]
    assert wb._continuous_record(cid)['cursor']['nextRepair']==order
    assert env.art(eid,'plan')['versions']==before['versions']
    assert wb.draft_prompts(eid)['segments']['G02']['txt'].startswith('【分镜参考】')


def test_legacy_message_recovers_only_a_current_binding_failure(tmp_path,monkeypatch):
    from workbench.errors import Rejected
    from workbench.continuous import UserChange
    env,eid,cid,_,plan,pv,image=episode(tmp_path,removed=True)
    wb=env.wb
    def old_error(*args):
        raise Rejected('请在素材页确认必用图的目标段：开门参考')
    monkeypatch.setattr(wb,'_continuous_execute',old_error)
    with pytest.raises(UserChange):
        wb._run_continuous(cid)
    record=wb._continuous_record(cid)
    assert record['state']=='running' and record['cursor']['promptBindingRecovery']['plan']==plan
    assert not record['cursor'].get('nextRepair')
