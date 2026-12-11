"""A retained manuscript can finish after its continuous worker already exited."""
import pytest

from test_continuous_wake import run_record
from test_planwriting import make_shooting_episode
from workbench.app import Worker
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.storage import canonical


def failed_episode(tmp_path):
    env,_,eid=make_shooting_episode(tmp_path,[dict(id='SEG01',order=1,sceneId='S01',
        duration_ms=5000,action='进门')],initial_assets=False)
    wb=env.wb
    wb.set_optional_stage(eid,'stress',True,'验证接续')
    wb.open_stage(eid,'asset_design')
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design',phase='draft')
    rid=wb.create_task(eid,'asset_design','按采用稿整理素材清单',command_id='original')['runId']
    raw=dict(strategy='lightweight',assets=[dict(id='hallway-scene',kind='scene',title='玄关',
        description='玄关亮地砖与通向内部的短走廊',imagePrompt='空玄关',sceneIds=['S01'])])
    (wb.store.run_dir(rid)/'raw-response-2.txt').write_bytes(canonical(raw))
    with transaction(wb.db_path) as db:
        wb._finish(rid,'failed',reason='回包两次不符合契约',attempts=1,db=db)
    wb._continuous_cursor(cid,queue=[rid],ownedRuns=[rid],runId=rid,formatRound=2)
    wb._continuous_update(cid,state='failed',reason='原任务已补正一次，仍未通过：原图编号')
    assert wb.changed_continuous_runs()==[]
    assert wb.retry_run(rid,command_id='recover')['runId']==rid
    return env,eid,cid,rid


@pytest.mark.parametrize('route',['control','worker','restart'])
def test_late_receipt_reaches_expert_and_worksheet(tmp_path,monkeypatch,route):
    env,eid,cid,rid=failed_episode(tmp_path)
    wb=env.wb
    handed=[]
    initialize=wb.initialize_asset_worksheet
    def worksheet(episode,version,command):
        initialize(episode,version,command)
        handed.append((episode,version))
        raise Halt()  # Only the image provider and subsequent stages are out of scope.
    monkeypatch.setattr(wb,'initialize_asset_worksheet',worksheet)
    if route=='worker':
        Worker(wb,inline=True).submit(rid)
    else:
        env.drain(rid)
        if route=='control':
            with transaction(wb.db_path) as db:
                wb._claim_resume(db,cid)
        else:
            assert wb.restart_continuous_runs()==[cid]
            assert wb.restart_continuous_runs()==[]
        wb._advance_continuous(cid)
    art=env.art(eid,'asset_design')
    version,=art['versions']
    run=wb._continuous_record(cid)
    assert handed==[(eid,version['id'])],(run['state'],run['reason'])
    assert art['adopted_version_id']==version['id']
    assert [r['need_key'] for r in wb.asset_worksheet(eid)['rows']]==['hallway-scene']
    assert run['state']=='running' and not run['cursor']['queue']
    if route!='control':
        assert run['cursor']['formatRound']==2
    assert wb.changed_continuous_runs()==[]
    assert env.images.sent==0 and not any(call.run_id==rid for call in env.codex.calls+env.ag.calls)
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM ai_decision WHERE continuous_id=? AND kind='expert_judgment' AND ref=? AND json_extract(detail,'$.decision')='adopt'",(cid,version['id'])).fetchone()[0]==1
        assert tuple(db.execute('SELECT status,format_attempts FROM run WHERE id=?',(rid,)).fetchone())==('succeeded',1)
        assert db.execute('SELECT count(*) FROM run WHERE task_id=(SELECT task_id FROM run WHERE id=?)',(rid,)).fetchone()[0]==1
        assert db.execute("SELECT count(*) FROM ai_decision WHERE continuous_id=? AND kind='adopt' AND json_extract(detail,'$.gate.versionId')=?",(cid,version['id'])).fetchone()[0]==1


@pytest.mark.parametrize('case',['pause','newer','old_success','unowned','unrelated','cancelled','hold'])
def test_no_wake_for_unrelated_or_held_episode(tmp_path,case):
    env,eid,cid,rid=failed_episode(tmp_path)
    wb=env.wb
    env.drain(rid)
    if case=='newer':
        run_record(env,eid,state='done')
    with transaction(wb.db_path) as db:
        change={'pause':'pause_requested=1', 'newer':'pause_requested=0',
            'old_success':'updated_at=updated_at+1000',
            'unowned':"cursor=json_set(cursor,'$.ownedRuns',json('[]'))",
            'unrelated':"cursor=json_set(cursor,'$.runId','other')",
            'cancelled':"state='cancelled'",
            'hold':"cursor=json_set(cursor,'$.unknownExpertRequest',json('{}'))"}[case]
        db.execute('UPDATE continuous_run SET '+change+' WHERE id=?',(cid,))
    assert wb.changed_continuous_runs()==wb.restart_continuous_runs()==[]
    assert not env.art(eid,'asset_design')['adopted_version_id']
    assert not env.codex.calls and not env.ag.calls and not env.images.sent


def test_restart_and_completion_claim_the_same_receipt_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    env,eid,cid,rid=failed_episode(tmp_path)
    wb=env.wb
    env.drain(rid)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=[pool.submit(fn) for fn in (wb.restart_continuous_runs,wb.changed_continuous_runs)]
        assert [item for result in results for item in result.result()]==[cid]
    wb.pause_continuous(cid)
    wb._advance_continuous(cid)
    assert wb._continuous_record(cid)['state']=='paused'
    assert not env.codex.calls and not env.ag.calls and not env.images.sent


@pytest.mark.parametrize('edited',[False,True])
def test_late_linked_retry_respects_subsequent_director_edit(tmp_path,edited):
    from test_continuous_format_switch import make_run,fail
    env,eid,cid,rid=make_run(tmp_path)
    wb=env.wb
    fail(wb,rid)
    wb._continuous_update(cid,state='failed',reason='原任务未完成')
    child=wb.retry_run(rid,command_id='director-retry')['runId']
    env.drain(child)
    art=env.art(eid,'story')
    if edited:
        manuscript=dict(art['versions'][-1]['content'],title='导演新标题')
        wb.save_manual(art['id'],None,manuscript,'director-edit')
    before=len(env.codex.calls)
    assert wb.changed_continuous_runs()==([] if edited else [cid])
    if not edited:
        wb._continuous_execute(cid)
        current=wb._continuous_record(cid)['cursor']
        assert child in current['ownedRuns'] and not current['queue']
    assert len(env.codex.calls)==before and not env.ag.calls
