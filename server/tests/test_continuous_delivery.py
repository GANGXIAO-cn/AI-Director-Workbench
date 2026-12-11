"""J: real delivery/package receipts, isolated files and no external executors."""
import pytest
from helpers import Env
from workbench.continuous import Halt


@pytest.mark.parametrize("replace_image", [False, True])
def test_delivery_repairs_bindings_on_existing_images(tmp_path, monkeypatch, replace_image):
    from copy import deepcopy
    from test_continuous_wake import run_record

    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [4000, 4000], "G02": [6000]}, deliver=False)
    wb, eid = env.wb, case['eid']
    plan_id = env.art(eid, 'plan')['adopted_version_id']
    image = case['img']['versionId']
    grid = env.image(case['pid'], eid, name='交接九宫格', grid=True)['versionId']
    if replace_image:
        alternate = env.image(case['pid'], eid, name='开门的参考图', rgb=(50,75,90))['versionId']
        wb.bind_required_image(eid, image, ['S01','S03'], plan_id, 'worksheet', 'original', '旧动作用图', None)
        wb.bind_required_image(eid, alternate, ['S02'], plan_id, 'worksheet', 'alternate', '开门动作用图', None)
    else:
        wb.mark_image(eid, image, 'required', ['S01', 'S03'], command_id='director-reference',
                      requirement=dict(reason='保持制服一致'))
    wb.set_grid_cell(eid, grid, 4, 0, plan_id, 'S01', 100, 'grid-4')
    wb.set_grid_cell(eid, grid, 5, 0, plan_id, 'S03', 200, 'grid-5')
    changed = deepcopy(case['plan'])
    a, b = changed['shots'][:2]
    a['action'], b['action'] = b['action'], a['action']
    current, _ = env.save_adopt(eid, 'plan', changed, 'swap-actions')
    cid = run_record(env, eid)
    def issues():
        return {p.get('kind'): p for p in wb.delivery_problems(eid, 'trial', ['G01'])[0]}

    before_calls = {k: len(v.calls) for k, v in wb.executors.items()}
    original_cells = wb.grid_bindings(eid, grid)
    for _ in range(2):
        findings = issues()
        assert 'grid_binding_drift' not in findings and 'binding_drift' not in findings
        if replace_image:
            assert findings['required_reference']['versionId'] == alternate
    assert wb.grid_bindings(eid, grid) == original_cells
    assert env.art(eid, 'plan')['adopted_version_id'] == current
    assert before_calls == {k: len(v.calls) for k, v in wb.executors.items()}

    # The stored offset becomes invalid; subsequently the shot itself disappears.
    changed['shots'][0]['duration_ms'] = 50
    from workbench.db import dumps
    with env.db() as db:
        db.execute('UPDATE version SET content=? WHERE id=?', (dumps(changed), current))
    assert issues()['grid_binding_drift']['cell'] == 4
    changed['shots'][0]['id'] = 'S04'
    with env.db() as db:
        db.execute('UPDATE version SET content=? WHERE id=?', (dumps(changed), current))
    assert '已不在' in issues()['grid_binding_drift']['problem']


def test_historical_product_fingerprint_through_full_export(tmp_path):
    from workbench.db import dumps
    env = Env(tmp_path)
    case = env.full_episode(segments={'G01': [4000]}, deliver=False)
    wb, eid = env.wb, case['eid']
    master = env.image(case['pid'], eid, name='商品主图', category='product_reference', rgb=(77,100,40))['versionId']
    scene = env.image(case['pid'], eid, name='商品摆放图', category='scene', rgb=(60,70,80))['versionId']
    with env.db() as db:
        db.execute('INSERT OR REPLACE INTO episode_product_rule VALUES(?,1)', (eid,))
        db.execute('INSERT INTO episode_product VALUES(?,?,?,?)',
                   (eid, 'product', master, dumps(dict(code='product', name='商品', sha256=wb.asset_version(master)['sha256']))))
    wb.save_product_placement(eid, 'product', 'S01', '沿用桌面摆放', scene, '桌面可见', 'placement')
    wb.mark_image(eid, scene, 'required', ['S01'])
    content = wb._continuous_version(case['prompts'])
    content['segments']['G01']['refs'].append(dict(kind='image', assetVersionId=scene, label='图片2', role='桌面商品', shots=['S01']))
    content['segments']['G01']['txt'] += ' 图片2 为桌面商品。'
    env.save_adopt(eid, 'prompts', content, 'product-prompt')
    def placement(db):
        return dict(db.execute('SELECT * FROM product_placement WHERE episode_id=?', (eid,)).fetchone())
    with env.db() as db:
        original = placement(db)
        db.execute("UPDATE product_placement SET shot_hash='old' WHERE episode_id=?", (eid,))
        count = db.execute('SELECT count(*) FROM task').fetchone()[0]
    calls = {k: len(v.calls) for k,v in wb.executors.items()}
    assert not wb.delivery_problems(eid, 'full')[0]
    with env.db() as db:
        assert placement(db) == dict(original, shot_hash='old')
    pack = wb.deliver(eid, 'full', 'product-export')
    assert wb.verify_delivery(pack['deliveryId'])['ok']
    with env.db() as db:
        assert placement(db) == original
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == count
    assert calls == {k: len(v.calls) for k,v in wb.executors.items()}


def test_delivery_dispatches_only_the_identified_plan_segments(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    from workbench.db import transaction

    env = Env(tmp_path)
    case = env.full_episode(segments={'G01': [5000], 'G02': [9000]}, deliver=False)
    wb, eid = env.wb, case['eid']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE kickoff SET spec=json_set(spec,'$.segmentMaxSeconds',8) WHERE episode_id=?", (eid,))
    cid = run_record(env, eid)
    problem = next(p for p in wb.delivery_problems(eid,'full')[0] if '8 秒上限' in p['problem'])
    assert problem['segment'] == 'G02' and 'G02' not in problem['problem']
    from workbench import deliveryrepair
    requests=[]
    monkeypatch.setattr(deliveryrepair,'repair',lambda service,run,finding: requests.append(finding['segment']) or True)
    assert wb._continuous_delivery_problem(cid,problem)
    assert requests==['G02']
    with pytest.raises(Halt):
        wb._continuous_delivery_problem(cid,dict(stage='spec',problem='本集总时长不足'))
    assert requests==['G02'] and wb._continuous_record(cid)['cursor']['stage']=='delivery'


def test_legacy_delivery_overrun_writes_and_merges_only_second_segment(tmp_path, monkeypatch):
    import json
    from test_continuous_wake import run_record
    from workbench.db import transaction
    from workbench.executors.fake import draft, sections

    env = Env(tmp_path)
    case = env.full_episode(segments={'G01': [3000, 2000], 'G02': [3000, 3000, 3000]}, deliver=False)
    wb, eid = env.wb, case['eid']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE kickoff SET spec=json_set(spec,'$.segmentMaxSeconds',8) WHERE episode_id=?", (eid,))
    cid = run_record(env, eid)
    issue = next(p for p in wb.delivery_problems(eid,'full')[0] if '8 秒上限' in p['problem'])
    original=env.art(eid,'plan')['adopted_version_id']
    calls=[]
    def writer(req):
        assert req.purpose=='delivery_repair'
        material=json.loads(req.prompt.split('\n')[-1])
        calls.append(material['segment'])
        assert {s['segment'] for s in material['shots']}=={'G02'}
        txt=material['current']['txt']
        return dict(reason='只收紧本段动作停顿',txt=txt.replace('00:09.000','00:07.000'),
                    durations=[dict(shot=s['id'],ms=d) for s,d in zip(material['shots'],[3000,2000,2000])])
    wb.executors[wb.episode_expert(eid)['provider']].script=[writer]
    assert wb._continuous_delivery_problem(cid,issue)
    problems,ctx=wb.delivery_problems(eid,'full')
    assert not problems, problems
    assert calls==['G02'] and env.art(eid,'plan')['adopted_version_id']==original
    assert ctx['plan']['shots'][:2]==case['plan']['shots'][:2]
    assert sum(s['duration_ms'] for s in ctx['plan']['shots'] if s['segment']=='G02')==7000
    assert wb.verify_delivery(wb.deliver(eid,'full','local-package')['deliveryId'])['ok']


@pytest.mark.parametrize("strict", [True, False])
def test_delivery_repair_wire_format_and_saved_patch(tmp_path, monkeypatch, strict):
    import json
    from copy import deepcopy
    from jsonschema import validate
    from test_continuous_wake import run_record
    from workbench import deliveryrepair
    from workbench.db import transaction

    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [4000, 2000], "G02": [4000, 5000]}, deliver=False)
    wb, eid = env.wb, case["eid"]
    with transaction(wb.db_path) as db:
        db.execute("UPDATE kickoff SET spec=json_set(spec,'$.segmentMaxSeconds',8) WHERE episode_id=?", (eid,))
    cid = run_record(env, eid)
    snapshot = wb.delivery_problems(eid, "full")
    issue = next(p for p in snapshot[0] if "8 秒上限" in p["problem"])
    executor = wb.executors[wb.episode_expert(eid)["provider"]]
    executor.strict_schema = strict
    original = deepcopy(deliveryrepair.PATCH)
    sent = []

    def reply(req):
        sent.append(req)
        assert req.purpose == "delivery_repair"
        material = json.loads(req.prompt.splitlines()[-1])
        assert material["segment"] == "G02" and material["fixTiming"]
        result = dict(reason="只改时窗", txt=material["current"]["txt"].replace("00:09.000", "00:08.000"),
                      durations=[dict(shot=material["shots"][-1]["id"], ms=4000)])
        if strict:
            assert set(req.schema["required"]) == set(req.schema["properties"])
            assert "replacements" in req.prompt
            result["replacements"] = []
        else:
            assert req.schema == original
        validate(result, req.schema)
        return result

    executor.script = [reply, lambda req: pytest.fail("已保存的修正不得重新派单")]
    assert deliveryrepair.repair(wb, cid, issue)
    # Simulate an older saved patch which predates the replacements field.
    path, = (wb.store.root / "runs" / "delivery-repairs" / cid).glob("*/result.json")
    previous = json.loads(path.read_bytes())
    previous.pop("replacements", None)
    path.write_text(json.dumps(previous))
    # Only an identical input is a cache hit. The patched package has a new duration.
    with monkeypatch.context() as patch:
        patch.setattr(wb, "delivery_problems", lambda *_: snapshot)
        assert deliveryrepair.repair(wb, cid, issue)
    assert len(sent) == 1 and deliveryrepair.PATCH == original
    problems, ctx = wb.delivery_problems(eid, "full")
    assert not problems and ctx["plan"]["shots"][:2] == case["plan"]["shots"][:2]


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
    before=len(env.codex.calls)
    with pytest.raises(Halt):
        wb._continuous_delivery(cid)
    rec=next(r for r in wb.delivery_checklist(eid)['roleReceipts'] if r['stage']=='plan')
    assert not rec['ruling'] and len(env.codex.calls)==before
    assert '回执' in wb._continuous_record(cid)['reason']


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
        from test_stress_repairs import discussion
        env.codex.script=[lambda req:discussion(req,{'title':None}),lambda req:draft(req,title='First Night Shift Revised')]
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
    for method in ('_continuous_confirm_supplements','_image_fill_records','_continuous_cast'):
        monkeypatch.setattr(wb,method,lambda *args,_name=method,**kw:called.append(_name) or ([] if _name=="_continuous_confirm_supplements" else True))
    monkeypatch.setattr(wb,'_continuous_create',lambda *a,**k:pytest.fail('11 不得回派写稿'))
    problem=dict(stage=stage,segment='G01' if stage=='cast' else None,file=None,problem='本项核验问题')
    if stage in ('space','cast'):
        assert wb._continuous_delivery_problem(cid,problem)
        assert called
    else:
        with pytest.raises(Halt):wb._continuous_delivery_problem(cid,problem)
        assert wb._continuous_record(cid)['cursor']['stage']=='delivery'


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
        assert not db.execute("SELECT 1 FROM impact WHERE source_ref=? AND kind='workflow_change' AND state='pending'",('stress:'+changed,)).fetchone()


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
    before=len(env.codex.calls)
    assert wb._continuous_delivery_problem(cid,issue)
    remaining,ctx=wb.delivery_problems(eid,'full')
    assert not remaining and len(env.codex.calls)==before
    assert reference in [r['assetVersionId'] for r in ctx['prompts']['segments']['G02']['refs']]
    assert reference not in [r['assetVersionId'] for r in ctx['prompts']['segments']['G01']['refs']]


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
    assert not problems
    monkeypatch.setattr(wb,'_continuous_delivery_problem',lambda *a:pytest.fail('空变更不应派发'))
    assert wb._continuous_prepare_handoff(cid)
    assert wb._continuous_record(cid)['cursor']['stage']=='delivery'


def test_legacy_pending_recheck_next_repair_is_cleared_instead_of_rewriting_assets(tmp_path,monkeypatch):
    env,case,cid=fixture(tmp_path);wb=env.wb
    wb._continuous_cursor(cid,stage='asset_design',nextRepair=dict(stage='asset_design',method='guided',reason='待复核：09 提示词已采用新稿，须核对依赖内容'))
    def unexpected(*args,**kwargs):pytest.fail('待复核不应派发给 07 素材改稿')
    monkeypatch.setattr(wb,'_continuous_create',unexpected)
    wb._expert_repair_step(cid)
    assert wb._continuous_record(cid)['cursor'].get('nextRepair') is None


def test_three_verified_trial_packets_reuse_latest_without_fourth_write(tmp_path,monkeypatch):
    from helpers import Env
    from workbench.storage import sha256_bytes
    env=Env(tmp_path)
    case=env.full_episode(deliver=False)
    wb,eid=env.wb,case['eid']
    original=wb._write_delivery
    stamps=[]
    def write(root,did,scope,ctx):
        files=original(root,did,scope,ctx)
        data=str(len(stamps)).encode()
        (root/'核验说明.txt').write_bytes(data)
        files['核验说明.txt']=sha256_bytes(data)
        stamps.append(did)
        return files
    monkeypatch.setattr(wb,'_write_delivery',write)
    history=[]
    for i in range(3):
        result=wb.deliver(eid,'trial','trial-v'+str(i),['G01'])
        assert wb.verify_delivery(result['deliveryId'])['ok']
        history.append(result['deliveryId'])
    assert len(set(history))==3
    count=len(stamps)
    for cmd in ('recover','recover','recover-again'):
        assert wb.deliver(eid,'trial',cmd,['G01'])['deliveryId']==history[-1]
    assert len(stamps)==count
    assert wb.deliver(eid,'trial','other-range',['G02'])['deliveryId'] not in history


def test_unresolved_supplement_preserves_evidence_without_retrying_or_rewriting(tmp_path,monkeypatch):
    env,case,cid=fixture(tmp_path)
    wb=env.wb
    calls=[]
    monkeypatch.setattr(wb,'delivery_problems',lambda *a:([dict(stage='space',problem='补充未确认')],None))
    monkeypatch.setattr(wb,'_continuous_confirm_supplements',lambda c,stage:calls.append(stage) or ['围裙状态缺少对应场次'])
    monkeypatch.setattr(wb,'_continuous_create',lambda *a,**k:pytest.fail('11 不得因补充回派写稿'))
    with pytest.raises(Halt):
        wb._continuous_prepare_handoff(cid)
    state=wb._continuous_record(cid)
    assert calls==['delivery'] and state['cursor']['stage']=='delivery'
    assert '围裙状态缺少对应场次' in state['reason'] and not state['cursor'].get('nextRepair')
