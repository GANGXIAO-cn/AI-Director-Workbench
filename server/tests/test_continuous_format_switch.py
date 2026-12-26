"""Small, offline run-chain scenarios; no full production or real model requests."""
import json
import pytest
from helpers import Env
from test_continuous_wake import run_record
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.executors.base import ExecOutcome


def make_run(tmp_path):
    env=Env(tmp_path); _,eid=env.new_episode(plan={'create':{'provider':'codex'},'review':{'provider':'antigravity'}}); wb=env.wb
    cid=run_record(env,eid)
    rid=wb.create_task(eid,'story','起草故事',command_id='task')['runId']
    wb._continuous_cursor(cid,queue=[rid],ownedRuns=[rid],runId=rid)
    return env,eid,cid,rid


def fail(wb,rid,reason='schema'):
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET status='failed',reason=?,diagnostic=? WHERE id=?",(reason,reason,rid))


def decisions(env,cid):
    with env.db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM ai_decision WHERE continuous_id=? AND kind='retry_executor'",(cid,))]


def claim(wb,cid,auto=None):
    wb._continuous_update(cid,state='paused' if auto is None else 'waiting_external')
    with transaction(wb.db_path) as db:wb._claim_resume(db,cid,auto=auto)


def test_format_retry_keeps_selected_writer_and_settings(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb
    env.codex.script=[lambda req:ExecOutcome(False,error_class='schema',diagnostic='bad JSON')]*2
    with pytest.raises(Halt):wb._continuous_execute(cid)
    assert len(env.codex.calls)==2 and not decisions(env,cid) and not env.ag.calls
    assert wb._continuous_record(cid)['state']=='failed'
    assert wb.changed_continuous_runs(now=wb.clock()+600)==[]
    with env.db() as db:
        plan=json.loads(db.execute('SELECT executor_plan FROM kickoff WHERE episode_id=?',(eid,)).fetchone()[0])
        assert plan['create']['provider']=='codex' and plan['review']['provider']=='antigravity'
        assert db.execute('SELECT count(*) FROM stage_executor').fetchone()[0]==0


@pytest.mark.parametrize('real_edit',[False,True])
def test_manual_success_claimed_before_user_change_detection(tmp_path,real_edit):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    child=wb.retry_run(rid,provider='antigravity',command_id='director-retry')['runId']
    wb.execute_run(child)
    art=env.art(eid,'story');version=art['versions'][-1]
    if real_edit:
        content=dict(version['content']);content['title']='导演的新标题'
        manual=wb.save_manual(art['id'],None,content,'director-edit')['versionId']
    claim(wb,cid)
    cursor=wb._continuous_record(cid)['cursor']
    assert child in cursor['ownedRuns']
    if real_edit:
        assert cursor['userDrafts']['story']==manual and not cursor['queue']
    else:
        assert cursor['queue']==[child] and not cursor.get('userDrafts')
        wb._continuous_execute(cid)
        assert not wb._continuous_record(cid)['cursor']['queue']


def test_checkpoint_claims_success_without_reconcile(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    child=wb.retry_run(rid,provider='antigravity',command_id='manual')['runId'];wb.execute_run(child)
    assert wb._continuous_checkpoint(cid)['cursor']['queue']==[child]


def test_resume_uses_director_branch_before_old_order(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb
    wb.execute_run(rid)
    art=env.art(eid,'story')
    base=art['versions'][-1]
    selected=wb.save_manual(art['id'],None,dict(base['content'],title='导演版本'),'edit')['versionId']
    stale=wb.create_task(eid,'story','只修改标题',base_version_id=base['id'])
    from workbench.executors.fake import draft
    env.codex.script=[lambda req:draft(req,title='旧稿分支标题')]
    wb.execute_run(stale['runId'])
    sibling=env.art(eid,'story')['versions'][-1]['id']
    job=wb.create_task(eid,'story','旧稿返修',base_version_id=sibling)
    fail(wb,job['runId'])
    repair=dict(stage='story',baseVersionId=sibling,method='expert',reason='只改旧稿')
    wb._continuous_cursor(cid,queue=[job['runId']],ownedRuns=[rid,stale['runId'],job['runId']],
                          runId=job['runId'],nextRepair=repair)
    claim(wb,cid)
    wb._expert_repair_step(cid)
    cursor=wb._continuous_record(cid)['cursor']
    assert cursor['userDrafts']['story']==selected
    assert not cursor['queue'] and not cursor['nextRepair']
    wb._continuous_stage(cid,'story')
    assert env.art(eid,'story')['adopted_version_id']==selected


def test_replayed_expert_order_uses_existing_receipt_after_model_change(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb
    wb._continuous_execute(cid,rid)
    art=env.art(eid,'story');base=art['versions'][-1]['id']
    old=wb.create_task(eid,'story','只修改标题\n故事稿须同时填写 title 标题。',base_version_id=base,repair_decision='order',
                       command_id=f'{cid}:ordered-repair:order')
    wb._continuous_execute(cid,old['runId'])
    wb.save_stage_executor(art['id'],'create','antigravity','changed-model')
    job=wb._continuous_create(cid,'story','只修改标题',base=base,repair_decision='order')
    assert job==old and not env.ag.calls


@pytest.mark.parametrize('status',['queued','running'])
def test_manual_inflight_waits_and_wakes(tmp_path,status):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    child=wb.retry_run(rid,provider='antigravity',command_id='manual')['runId']
    with transaction(wb.db_path) as db:db.execute('UPDATE run SET status=? WHERE id=?',(status,child))
    claim(wb,cid)
    if status=='running':
        # Use the real orchestration catch, before any stage is generated.
        assert wb._run_continuous(cid)['state']=='running'
        assert wb._continuous_record(cid)['cursor']['waitingRun']==child
        assert wb.changed_continuous_runs()==[]
        with transaction(wb.db_path) as db:db.execute("UPDATE run SET status='queued' WHERE id=?",(child,))
        wb.execute_run(child)
        assert wb.changed_continuous_runs()==[cid]
    wb._continuous_execute(cid)
    assert not wb._continuous_record(cid)['cursor'].get('waitingRun')
    assert len(env.ag.calls)==1 and not [r for r in env.codex.calls if r.purpose!='expert_rule']


def test_manual_failed_retry_keeps_directors_latest_selection(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    child=wb.retry_run(rid,provider='antigravity',command_id='manual')['runId'];fail(wb,child)
    claim(wb,cid);wb._continuous_execute(cid)
    record=decisions(env,cid)[0]
    assert json.loads(record['detail'])['from']=='antigravity'
    assert json.loads(record['detail'])['to']=='antigravity'


@pytest.mark.parametrize('single_provider',[False,True])
def test_no_candidate_or_second_format_failure_stops(tmp_path,single_provider):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    if single_provider:wb.executors={'codex':env.codex}
    env.codex.script=[lambda req:ExecOutcome(False,error_class='schema')]*2
    with pytest.raises(Halt):wb._continuous_execute(cid)
    reason=wb._continuous_record(cid)['reason']
    assert '已补正一次' in reason and not env.ag.calls and len(env.codex.calls)==1
    assert len(decisions(env,cid))==1


@pytest.mark.parametrize('recovery',['retry','restart-retry'])
@pytest.mark.parametrize('boundary',['auto','continue','manual'])
def test_auto_descendant_inherits_budget_but_director_can_retry(tmp_path,recovery,boundary):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    b=wb.retry_run(rid,provider='antigravity',command_id=f'{cid}:format-switch:0:{rid}')['runId']
    fail(wb,b,'network' if recovery=='retry' else '服务重启时中断')
    c=wb.retry_run(b,command_id=f'{cid}:{recovery}:{b}')['runId'];fail(wb,c)
    claim(wb,cid,auto=[])
    assert wb._continuous_record(cid)['cursor'].get('formatRound',0)==0
    if boundary=='continue':
        # A director resume, unlike waking the stopped chain, explicitly permits one more attempt.
        claim(wb,cid)
        wb._continuous_execute(cid)
        assert len(env.ag.calls) + len(env.codex.calls) == 1
        assert len(decisions(env,cid))==1 and not wb._continuous_record(cid)['cursor']['queue']
        return
    elif boundary=='manual':
        m=wb.retry_run(c,command_id='director-retry')['runId'];fail(wb,m)
    with pytest.raises(Halt):wb._continuous_execute(cid)
    assert len(decisions(env,cid))==1
    assert not env.ag.calls and not env.codex.calls


def test_crash_after_switch_command_recovers_receipt_once(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    b=wb.retry_run(rid,provider='antigravity',command_id=f'{cid}:format-switch:0:{rid}')['runId']
    fail(wb,b)
    assert not decisions(env,cid)
    claim(wb,cid,auto=[])
    wb._continuous_checkpoint(cid);wb._continuous_checkpoint(cid)
    records=decisions(env,cid)
    assert len(records)==1 and records[0]['ref']==b
    assert json.loads(records[0]['detail'])['round']==0
    assert wb._continuous_record(cid)['cursor']['queue']==[b]
    with pytest.raises(Halt):wb._continuous_execute(cid)
    with env.db() as db:assert db.execute('SELECT count(*) FROM run').fetchone()[0]==2


@pytest.mark.parametrize('reason',['network','authentication','timeout'])
def test_nonformat_uses_existing_recovery(tmp_path,reason):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid,reason)
    env.codex.script=[lambda req:ExecOutcome(False,error_class=reason)]
    with pytest.raises(Halt):wb._continuous_execute(cid)
    assert not decisions(env,cid)
    assert wb._continuous_record(cid)['cursor']['blocks'][0]['kind']==('auth' if reason=='authentication' else 'transient')


def test_direct_run_claims_manual_child_without_switch(tmp_path):
    from test_image_assess import fixture, reply, assessment
    env,eid,vid=fixture(tmp_path);wb=env.wb;cid=run_record(env,eid)
    rid=wb.prepare_image_assess(eid,[vid],'assess')['runId']
    wb._continuous_cursor(cid,ownedRuns=[rid],directRuns={rid:rid})
    fail(wb,rid)
    env.codex.script=[reply([assessment(vid)])]
    child=wb.retry_run(rid,command_id='manual')['runId'];wb.execute_run(child)
    assert wb._continuous_run_direct(cid,rid)==child
    assert wb._continuous_record(cid)['cursor']['directRuns'][rid]==child
    assert not decisions(env,cid)
    assert wb.finish_image_assess(child)[0]['versionId']==vid


def test_review_override_does_not_replace_writer_on_retry(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    wb.save_stage_executor(env.art(eid,'story')['id'],'review','antigravity','test-model',None,'stage-review')
    wb._continuous_cursor(cid,stage='story')
    wb._continuous_execute(cid)
    with env.db() as db:
        retried=db.execute('SELECT * FROM run WHERE id=?',(decisions(env,cid)[0]['ref'],)).fetchone()
        assert retried['provider']=='codex' and retried['requested_model']!= 'test-model'


def test_invalid_reviewer_does_not_change_writer(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb;fail(wb,rid)
    with transaction(wb.db_path) as db:
        plan=json.loads(db.execute('SELECT executor_plan FROM kickoff WHERE episode_id=?',(eid,)).fetchone()[0])
        plan['review']=dict(provider='antigravity',model='invalid model name')
        plan['expert']=dict(provider='antigravity')
        db.execute('UPDATE kickoff SET executor_plan=? WHERE episode_id=?',(json.dumps(plan),eid))
    wb._continuous_execute(cid)
    assert json.loads(decisions(env,cid)[0]['detail'])['to']=='codex'


@pytest.mark.parametrize('reason',['回包两次不符合契约','已收到回包，未通过入库校验'])
def test_explicit_contract_reasons_switch(tmp_path,reason):
    env,eid,cid,rid=make_run(tmp_path);fail(env.wb,rid,reason)
    if reason.startswith('回包两次'):
        with pytest.raises(Halt):env.wb._continuous_execute(cid)
        assert not decisions(env,cid) and not env.codex.calls and not env.ag.calls
        return
    env.wb._continuous_execute(cid)
    assert len(decisions(env,cid))==1


def test_ingest_failure_does_not_switch(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);fail(env.wb,rid,'回包无法入库')
    with pytest.raises(Halt):
        env.wb._continuous_execute(cid)
    assert not decisions(env,cid) and not env.codex.calls and not env.ag.calls
    record=env.wb._continuous_record(cid)
    assert record['cursor']['queue']==[rid] and record['state']=='waiting_external'
    assert env.wb.changed_continuous_runs(now=env.wb.clock()+2)==[]
    assert env.wb.changed_continuous_runs(now=env.wb.clock()+90)==[cid]
    with pytest.raises(Halt):
        env.wb._continuous_execute(cid)
    assert not env.codex.calls and not env.ag.calls


def test_pause_while_waiting_prevents_auto_wake(tmp_path):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb
    with transaction(wb.db_path) as db:db.execute("UPDATE run SET status='running' WHERE id=?",(rid,))
    assert wb._run_continuous(cid)['state']=='running'
    wb.pause_continuous(cid);fail(wb,rid)
    assert wb.changed_continuous_runs()==[]
    assert wb._run_continuous(cid)['state']=='paused'


def test_repeated_invalid_json_resumes_original_task_with_previous_reply(tmp_path):
    from workbench.executors.fake import draft
    env=Env(tmp_path);case=env.full_episode(deliver=False);wb=env.wb
    eid=case['eid'];base=case['prompts'];cid=run_record(env,eid)
    job=wb.create_task(eid,'prompts','提交当前分镜对应的提示词和备注',base_version_id=base,prompt_images=False)
    rid=job['runId']
    wb._continuous_cursor(cid,stage='prompts',queue=[rid],ownedRuns=[rid])
    fail(wb,rid)
    bad='保留这段原稿 "unclosed'
    def invalid(req):
        (req.workdir.parent / f'raw-response-{req.attempt}.txt').write_text(bad)
        return ExecOutcome(False,error_class='schema',diagnostic='Expecting value')
    (wb.store.run_dir(rid)/'raw-response-1.txt').write_text(bad)
    before=len(env.codex.calls)
    env.codex.script=[invalid]
    with pytest.raises(Halt):wb._continuous_execute(cid)
    state=wb._continuous_record(cid)
    assert state['state']=='failed' and not state['cursor'].get('nextRepair')
    assert len(state['cursor']['queue'])==1
    assert wb.changed_continuous_runs(now=wb.clock()+600)==[]
    assert len(env.codex.calls)==before+1
    assert json.dumps(bad,ensure_ascii=False) in env.codex.calls[-1].prompt
    # Background recovery must stay stopped. A fresh explicit resume reuses the same writer once.
    claim(wb,cid,auto=[])
    with pytest.raises(Halt):wb._continuous_execute(cid)
    assert len(env.codex.calls)==before+1
    env.codex.script=[invalid]
    claim(wb,cid)
    with pytest.raises(Halt):wb._continuous_execute(cid)
    assert len(env.codex.calls)==before+2
    assert json.dumps(bad,ensure_ascii=False) in env.codex.calls[-1].prompt
    cursor=wb._continuous_record(cid)['cursor']
    with env.db() as db:
        attempts=db.execute('SELECT id,task_id,base_version_id FROM run WHERE task_id=?',(job['taskId'],)).fetchall()
        assert {r['id'] for r in attempts}==set(cursor['ownedRuns'])
        assert all(r['base_version_id']==base for r in attempts)
        assert not db.execute("SELECT 1 FROM version WHERE source_run_id IN (SELECT id FROM run WHERE task_id=?)",(job['taskId'],)).fetchone()
    assert env.art(eid,'prompts')['adopted_version_id']==base


def test_saved_format_failure_resumes_task_without_dispatching_content_repair(tmp_path,monkeypatch):
    env,eid,cid,rid=make_run(tmp_path);wb=env.wb
    fail(wb,rid)
    reason='本轮已重试过一次（codex），仍未通过：schema'
    wb._continuous_cursor(cid,queue=[],formatRound=1,nextRepair=dict(stage='story',method='patch',reason=reason))
    def unexpected(*args,**kwargs):pytest.fail('旧进度不应派发稿件返修')
    monkeypatch.setattr(wb,'_continuous_create',unexpected)
    wb._expert_repair_step(cid)
    assert not wb._continuous_record(cid)['cursor'].get('nextRepair')
    with env.db() as db:assert db.execute('SELECT count(DISTINCT task_id) FROM run').fetchone()[0]==1


def test_failed_contract_saves_failed_result_json(tmp_path):
    env=Env(tmp_path);_,eid=env.new_episode();wb=env.wb
    env.codex.script=[lambda req:ExecOutcome(True,structured=dict(title='缺梗概'))]*2
    rid=wb.create_task(eid,'story','起草故事',command_id='save-failed')['runId']
    wb.execute_run(rid)
    saved=wb.store.run_dir(rid)/'failed-result.json'
    assert saved.is_file() and '缺梗概' in saved.read_text(encoding='utf-8')


def test_saved_legacy_prompt_reply_repairs_actual_response_without_new_scope(tmp_path):
    from workbench.executors.fake import draft, sections
    env=Env(tmp_path); case=env.full_episode(deliver=False); wb=env.wb
    job=wb.create_task(case['eid'],'prompts','修改备注',base_version_id=case['prompts'],prompt_images=False)
    with transaction(wb.db_path) as db:
        previous = db.execute('SELECT * FROM run WHERE id=?',(job['runId'],)).fetchone()
        header, entries = wb._snapshot_parts(previous)
        header.pop('promptRevisionIndex')
        legacy = wb._enqueue_snapshot(db, header, entries, False)
    fail(wb,legacy)
    bad = '{"notes":"新备注"'
    (wb.store.run_dir(legacy) / 'raw-response-2.txt').write_text(bad)
    retried = wb.retry_run(legacy, command_id='legacy:format-switch:retry')
    def repair(req):
        packet = sections(req.prompt)
        assert 'segment_index' not in packet and 'prompt_scaffold' not in packet and 'base_version' not in packet
        assert json.dumps(bad,ensure_ascii=False) in packet['format_repair_source']
        return draft(req, notes='新备注')
    env.codex.script = [repair]
    env.drain(retried['runId'])
    saved = env.art(case['eid'], 'prompts')['versions'][-1]
    assert saved['content'] == dict(wb._continuous_version(case['prompts']), notes='新备注')
