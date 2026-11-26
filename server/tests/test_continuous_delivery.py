"""J: real delivery/package receipts, isolated files and no external executors."""
import pytest
from helpers import Env
from workbench.continuous import Halt


def fixture(tmp_path):
    env=Env(tmp_path);case=env.full_episode(deliver=False);wb=env.wb
    from test_continuous_wake import run_record
    return env,case,run_record(env,case['eid'])


def test_delivery_completes_without_preview_confirmation(tmp_path):
    env,case,cid=fixture(tmp_path);wb=env.wb
    assert wb._continuous_delivery(cid)
    current=wb._continuous_record(cid)
    assert current['state']=='done' and current['choice'] is None
    did=current['cursor']['deliveryId']
    assert wb.verify_delivery(did)['ok']
    with env.db() as db:assert db.execute('SELECT count(*) FROM package').fetchone()[0]==0
    assert not wb.delivery_view(did)['packages']


def test_delivery_recovers_missing_expert_decision_for_current_plan(tmp_path):
    env,case,cid=fixture(tmp_path)
    wb,eid=env.wb,case['eid']
    plan=env.art(eid,'plan')['adopted_version_id']
    with env.db() as db:
        adoption=db.execute('SELECT id FROM adoption WHERE version_id=?',(plan,)).fetchone()[0]
    wb._continuous_log(cid,'plan','adopt',adoption,'旧版采用回执',dict(versionId=plan))
    wb._continuous_cursor(cid,roleProtocol=True)
    assert wb._continuous_delivery(cid)
    with env.db() as db:
        rec=next(r for r in wb._role_receipts(db,eid) if r['stage']=='plan')
    assert rec['version']==plan and rec['ruling'] and rec['review']
    assert wb._continuous_record(cid)['state']=='done'


def test_expert_delivery_only_packages_on_download(tmp_path):
    from fastapi.testclient import TestClient
    from workbench.app import create_app
    env,case,cid=fixture(tmp_path);wb=env.wb
    wb.set_cooperation_mode(case['eid'],'expert','advanced')
    assert wb._continuous_delivery(cid)
    current=wb._continuous_record(cid);did=current['cursor']['deliveryId']
    assert current['state']=='done' and not current['cursor'].get('packageId')
    assert not wb.delivery_view(did)['packages']
    assert wb.verify_delivery(did)['ok']
    with TestClient(create_app(wb,inline_worker=True,token='test')) as client:
        result=wb.package(did,wb.delivery_view(did)['segments'],'explicit-download')
        entry,=wb.delivery_view(did)['packages']
        assert entry['id']==result['packageId']
        response=client.get('/api/package-download/'+entry['id'])
        assert response.status_code==200 and response.headers['content-disposition'].startswith('attachment;')
        assert response.content==wb.package_file(entry['id']).read_bytes()
        assert len(wb.delivery_view(did)['packages'])==1


def test_completed_finishing_resume_does_not_repeat_plan_review(tmp_path,monkeypatch):
    env,case,cid=fixture(tmp_path);wb=env.wb;eid=case['eid']
    wb._continuous_cursor(cid,finishingReceipt=dict(worksheetRefs=1, **{stage:env.art(eid,stage)['adopted_version_id'] for stage in ('plan','prompts')}))
    def unexpected(*args,**kwargs):raise AssertionError('unchanged finishing must not submit another review')
    monkeypatch.setattr(wb,'submit_review',unexpected)
    assert wb._continuous_finish_stages(cid)


@pytest.mark.parametrize('source',['expert','director'])
def test_publish_only_revision_goes_directly_to_verified_delivery(tmp_path,monkeypatch,source):
    from workbench.executors.fake import draft
    env,case,cid=fixture(tmp_path);wb=env.wb;eid=case['eid']
    publication=env.art(eid,'publish')['adopted_version_id']
    receipt=dict(worksheetRefs=1,plan=env.art(eid,'plan')['adopted_version_id'],prompts=case['prompts'])
    wb._continuous_cursor(cid,finishingReceipt=receipt)
    if source=='expert':
        wb._continuous_cursor(cid,nextRepair=dict(stage='publish',method='expert',baseVersionId=publication,reason='只改发布标题'))
        env.codex.script=[lambda req:draft(req,title='First Night Shift Revised')]
    else:
        art=env.art(eid,'publish')
        wb.save_manual(art['id'],publication,dict(wb._continuous_version(publication),title='First Night Shift Revised'),'edit-publish')
    # The fixture starts at publication and omits the optional earlier production stages.
    monkeypatch.setattr('workbench.continuous.STAGES',())
    monkeypatch.setattr(wb,'_continuous_stress',lambda cid:None)
    def unexpected(*args,**kwargs):pytest.fail('发布文案返修后重新进入素材或提示词流程')
    monkeypatch.setattr(wb,'_continuous_images',unexpected)
    monkeypatch.setattr(wb,'_continuous_finish_stages',unexpected)
    result=wb._advance_continuous(cid)
    assert result['state']=='done'
    assert wb.verify_delivery(result['cursor']['deliveryId'])['ok']
    latest=env.art(eid,'publish')['adopted_version_id']
    assert latest!=publication and wb._continuous_version(latest)['title']=='First Night Shift Revised'
    assert result['cursor']['finishingReceipt']==receipt
    assert env.art(eid,'prompts')['adopted_version_id']==case['prompts']


def test_missing_finishing_receipt_reuses_adopted_prompts(tmp_path,monkeypatch):
    env,case,cid=fixture(tmp_path);wb=env.wb
    wb._continuous_cursor(cid,stage='publish',ignoredVersions=[case['prompts']])
    def unexpected(*args,**kwargs):pytest.fail('已采用的提示词被重新起草')
    monkeypatch.setattr(wb,'_continuous_create',unexpected)
    assert wb._continuous_finish_stages(cid)
    assert wb._continuous_record(cid)['cursor']['finishingReceipt']['prompts']==case['prompts']


@pytest.mark.parametrize('stage',['space','cast','review','recheck','prompts','plan','assets','spec'])
def test_J_T1_delivery_problem_routes_and_spec_stops(tmp_path,monkeypatch,stage):
    env,case,cid=fixture(tmp_path);wb=env.wb;called=[]
    # The routing branch is tested separately from the real command tests in I/H.
    for method in ('_continuous_confirm_supplements','_image_fill_records','_continuous_cast','_continuous_create','_continuous_adopt','_continuous_cursor','_continuous_repair_delivery_assets','_continuous_images','_continuous_finish_stages'):
        monkeypatch.setattr(wb,method,lambda *a,_name=method,**k:called.append(_name) or True)
    monkeypatch.setattr(wb,'_continuous_prompt_checks',lambda c,v:called.append('_continuous_prompt_checks') or v)
    monkeypatch.setattr(wb,'_continuous_prompt_revision',lambda c,v,*a:called.append('_continuous_prompt_revision') or v)
    problem=dict(stage=stage,segment='G01' if stage in ('recheck','prompts') else None,file=None,problem='本次核验问题')
    if stage=='spec':
        with pytest.raises(Halt):wb._continuous_delivery_problem(cid,problem)
        assert wb._continuous_record(cid)['state']=='failed' and wb._continuous_record(cid)['choice'] is None
        assert problem['problem'] in wb._continuous_record(cid)['reason']
    else:
        wb._continuous_delivery_problem(cid,problem)
        expected={'space':'_image_fill_records','cast':'_continuous_cast','review':'_continuous_prompt_checks','recheck':'_continuous_prompt_revision','prompts':'_continuous_prompt_revision','plan':'_continuous_create','assets':'_continuous_repair_delivery_assets'}
        assert expected[stage] in called


def test_J_T1_same_problem_stops_after_two_repairs(tmp_path,monkeypatch):
    env,case,cid=fixture(tmp_path);wb=env.wb;calls=[]
    monkeypatch.setattr(wb,'delivery_problems',lambda *a:([dict(stage='space',segment=None,file=None,problem='空间尚未确认')],None))
    monkeypatch.setattr(wb,'_continuous_delivery_problem',lambda *a:calls.append(a) or True)
    with pytest.raises(Halt):wb._continuous_prepare_handoff(cid)
    assert len(calls)==2 and '空间尚未确认' in wb._continuous_record(cid)['reason']


def test_report_text_only_does_not_restart_production(tmp_path):
    env,case,cid=fixture(tmp_path);wb=env.wb;eid=case['eid']
    skipped=wb.episode_view(eid)['skippedStages']['stress']
    wb.set_optional_stage(eid,'stress',False,expected_reason=skipped)
    report=dict(retelling='交接完成',scope='正文',diagnosis='旧表述',issues=[],options=[],productionNotes=[dict(id='P01',sceneIds=[],note='保留“原定动作”')])
    original,_=env.save_adopt(eid,'stress',report,'report-original')
    changed,_=env.save_adopt(eid,'stress',dict(report,diagnosis='更新诊断文字',productionNotes=[dict(id='P01',sceneIds=[],note='保留‘原定动作’')]),'report-updated')
    from workbench import productionnotes
    with env.db() as db:
        assert original in productionnotes.context(db,eid)['reportVersionIds']
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM impact WHERE source_ref=? AND state='pending'",('stress:'+changed,)).fetchone()
    # Recover the same redundant impact left by an older service version.
    from workbench.db import transaction
    with transaction(wb.db_path) as db:
        art=dict(db.execute("SELECT * FROM artifact WHERE episode_id=? AND stage='stress'",(eid,)).fetchone())
        wb._record_impacts(db,art,[dict(target='workflow:prompts',reason='旧版传播')],'workflow_change','stress:'+changed)
    wb._continuous_settle_report_impacts(cid)
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM impact WHERE source_ref=? AND state='pending'",('stress:'+changed,)).fetchone()
    notes=[dict(id='P01',sceneIds=[],note='新增制作要求')]
    changed,_=env.save_adopt(eid,'stress',dict(report,productionNotes=notes),'report-production-change')
    with env.db() as db:
        assert db.execute("SELECT 1 FROM impact WHERE source_ref=? AND state='pending'",('stress:'+changed,)).fetchone()


def test_checklist_evidence_and_targeted_missing_reference(tmp_path, monkeypatch):
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[8000],"G02":[9000]},deliver=False)
    eid=case["eid"]
    reference=env.image(case["pid"],eid,name="桶身",rgb=(36,37,38))["versionId"]
    wb.mark_image(eid,reference,"required",requirement={"targetSegments":["G02"]})
    checklist=wb.delivery_checklist(eid)
    evidence=checklist["evidence"]
    assert evidence["segments"]==["G01","G02"] and evidence["durationMs"]==17000
    assert evidence["shots"]==2 and evidence["readableImages"]==1
    assert all(r["number"]>=1 for r in checklist["roleReceipts"])
    issue=next(p for p in checklist["problems"] if p.get("kind")=="required_reference")
    assert issue["file"]=="桶身" and issue["affectedSegments"]==["G02"]
    trial=wb.delivery_checklist(eid,"trial",["G01"])
    assert not trial["problems"] and trial["evidence"]["durationMs"]==8000
    from test_continuous_wake import run_record
    cid=run_record(env,eid)
    work=[]
    monkeypatch.setattr(wb,"_continuous_prompt_revision",lambda c,v,segs,note:work.append((segs,note)) or v)
    monkeypatch.setattr(wb,"_continuous_prompt_checks",lambda c,v:v)
    monkeypatch.setattr(wb,"_continuous_adopt",lambda *args:None)
    assert wb._continuous_delivery_problem(cid,issue)
    assert work[0][0]=={"G02"} and reference in work[0][1]


@pytest.mark.parametrize('reason',['schema','network'])
def test_resume_drops_only_stopped_legacy_format_rewrite(tmp_path,reason):
    from workbench.db import transaction
    env,case,cid=fixture(tmp_path);wb=env.wb;eid=case['eid'];base=case['prompts']
    source=wb.create_task(eid,'prompts','原任务',base_version_id=base)['runId']
    message='本轮已重试过一次（codex），仍未通过：解析失败'
    repair=wb.create_task(eid,'prompts',message+'。只返回当前请求指定段',base_version_id=base)['runId']
    wb.stop_run(repair)
    wb._continuous_cursor(cid,stage='prompts',queue=[repair],ownedRuns=[source,repair],runId=repair,
                          repairHistory={'prompts:prompts':[dict(runId=source,reason=message)]})
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET status='failed',reason=?,diagnostic='解析失败' WHERE id=?",(reason,source))
        db.execute("UPDATE continuous_run SET state='paused',pause_requested=1 WHERE id=?",(cid,))
        wb._claim_resume(db,cid)
    cursor=wb._continuous_record(cid)['cursor']
    if reason=='schema':
        assert cursor['queue']==[] and cursor['promptCandidate']==base and cursor['phase']=='verify'
    else:assert cursor['queue']==[repair]


def test_publish_recheck_compares_to_prompts_used_in_adopted_copy(tmp_path):
    env,case,cid=fixture(tmp_path);wb=env.wb;eid=case['eid']
    publication=env.art(eid,'publish')['adopted_version_id']
    prompts=wb._continuous_version(case['prompts'])
    sid=next(iter(prompts['segments']))
    before=prompts['segments'][sid]['txt']
    prompts['segments'][sid]['txt']=before+' Hold the final shot.'
    env.save_adopt(eid,'prompts',prompts,'changed-final-shot')
    changes=wb._publication_prompt_changes(eid,publication)
    assert set(changes['changedSegments'])=={sid}
    assert changes['changedSegments'][sid]['txt']==dict(before=before,after=before+' Hold the final shot.')
    assert changes['musicBasisChanged'] is False


def test_new_recheck_impact_gets_own_attempts_and_never_routes_to_stale_stage(tmp_path,monkeypatch):
    from workbench.db import dumps, transaction
    env,case,cid=fixture(tmp_path);wb=env.wb;eid=case['eid']
    # Simulate an older cursor where generic recheck attempts were exhausted and cursor.stage was asset_design.
    legacy_key=dumps(dict(stage='recheck',kind=None,segment=None,file=None))
    wb._continuous_cursor(cid,stage='asset_design',deliveryAttempts={legacy_key:2})
    with transaction(wb.db_path) as db:
        art=dict(db.execute("SELECT * FROM artifact WHERE episode_id=? AND stage='prompts'",(eid,)).fetchone())
        wb._record_impacts(db,art,[dict(target='workflow:publish',reason='09 提示词已采用新稿，须核对依赖内容')],'workflow_change','prompts:'+case['prompts'])
    problems,_=wb.delivery_problems(eid,'full')
    recheck=next(p for p in problems if p['stage']=='recheck' and '09 提示词' in p['problem'])
    assert recheck.get('impactId') and recheck.get('targetStage')=='publish'
    calls=[]
    monkeypatch.setattr(wb,'_continuous_delivery_problem',lambda c,p:calls.append(p) or True)
    with pytest.raises(Halt):
        wb._continuous_prepare_handoff(cid)
    # The new impact must get its own 2 attempts instead of failing immediately, and when exhausted must not hijack asset_design.
    assert len(calls)==2 and all(p['impactId']==recheck['impactId'] for p in calls)
    current=wb._continuous_record(cid)
    assert current['state']=='failed' and not current['cursor'].get('nextRepair')


def test_legacy_pending_recheck_next_repair_is_cleared_instead_of_rewriting_assets(tmp_path,monkeypatch):
    env,case,cid=fixture(tmp_path);wb=env.wb
    wb._continuous_cursor(cid,stage='asset_design',nextRepair=dict(stage='asset_design',method='guided',reason='待复核：09 提示词已采用新稿，须核对依赖内容'))
    def unexpected(*args,**kwargs):pytest.fail('待复核不应派发给 07 素材改稿')
    monkeypatch.setattr(wb,'_continuous_create',unexpected)
    wb._expert_repair_step(cid)
    assert wb._continuous_record(cid)['cursor'].get('nextRepair') is None
