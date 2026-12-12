"""Offline coverage of reminder evidence, dispatch and recovery boundaries."""
import json
import pytest
from test_batch2_local_revision import episode, note_setup, open_job, version
from test_continuous_wake import run_record
from test_revision_review import discussion
from workbench import localrevision as lr, noteprotocol as np, productionnotes as pn
from workbench.continuous import UserChange, Halt
from workbench.executors.fake import draft, sections


def test_record_checks_use_existing_status_rules(episode):
    env, _, eid = episode
    vid, _, record = note_setup(env, eid)
    doc = env.wb._continuous_version(vid)
    with env.db() as db:basis = pn.context(db, eid)
    response = {k:v for k,v in record.items() if k != 'reportVersionId'}
    assert not np.response_errors('asset_design', 'P01', response, doc, basis)
    assert not np.response_errors('asset_design', 'P01', dict(response, status='pending'), doc, basis)
    assert np.response_errors('asset_design', 'P01', dict(response, status='pending', reason=''), doc, basis)
    assert np.response_errors('asset_design', 'P01', dict(response, status='pending', owner='plan'), doc, basis)
    assert np.response_errors('asset_design', 'P01', dict(response, status='pending', whereIds=[]), doc, basis)
    assert np.response_errors('asset_design', 'P01', dict(response, status='assigned'), doc, basis)
    assert np.response_errors('asset_design', 'P01', dict(response, whereIds=['invented']), doc, basis)


def test_two_pending_reminders_are_registered_independently(episode):
    env, _, eid = episode
    wb = env.wb
    _, report, _ = note_setup(env, eid)
    notes = [dict(id=key, note=body, sceneIds=['S01']) for key, body in (
        ('P02', '托住盘底'), ('P05', '盘子留在桌面'))]
    env.save_adopt(eid, 'stress', dict(report, productionNotes=notes), 'two-reminders')
    art = env.art(eid, 'asset_design')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], dict(productionNoteResponses=[]), 'pending')['versionId']
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    for key in ('P02', 'P05'):
        with pytest.raises(UserChange):
            lr.repair_invalid_note(wb, cid, 'asset_design', vid)
        assert wb._continuous_record(cid)['cursor']['nextRepair']['noteKey'] == key
        response = dict(id=key, owner='asset_design', status='applied', whereIds=['lobster_platter'], reason='盘子的素材卡')
        job = open_job(env, eid, vid, lr.NOTES, key, 'register-'+key, whereIds=response['whereIds'], expectedResponse=response)
        def write(req):
            record = dict(response, evidence=[dict(whereId='lobster_platter', quote='金属盘上的大龙虾')])
            return draft(req, productionNoteResponses=json.dumps([record]))
        env.codex.script = [write]
        env.drain(job['runId'])
        vid = version(env, job)['id']
        if key=='P02':
            assert any('P05' in err for err in wb._continuous_note_errors(eid,'asset_design',wb._continuous_version(vid)))
    assert not wb._continuous_note_errors(eid,'asset_design',wb._continuous_version(vid))


def test_inspect_upstream_and_missing_record_then_executable_order(episode, monkeypatch):
    env, _, eid = episode
    wb = env.wb
    vid, _, record = note_setup(env, eid)
    cid = run_record(env, eid)
    inspected = []
    response = {k:v for k,v in record.items() if k != 'reportVersionId'}
    def decide(cid_, kind, obj, instruction, data, validate, **kw):
        catalog = data['evidenceCatalog']
        missing = next(r['key'] for r in catalog if r.get('status')=='missing') if any(r.get('status')=='missing' for r in catalog) else None
        key = missing or next(r['key'] for r in catalog if r['stage']=='script')
        if not data['inspectedSources']:
            a = dict(mode='inspect', whereIds=[], sourceKeys=[key], reason='查看上游依据')
            assert not validate(a)
            inspected.append(key)
            return a, 'lookup'
        assert data['inspectedSources'][key]['status'] in ('missing','provided')
        assert validate(dict(mode='inspect', whereIds=[], sourceKeys=[key], reason='重复空查'))
        assert validate(dict(mode='record', whereIds=['lobster_platter'], reason='留在本阶段待核验'))
        a = dict(mode='record', whereIds=['lobster_platter'], reason='登记已有原文', response=response)
        assert not validate(a)
        return a, 'record'
    monkeypatch.setattr(wb, '_continuous_bounded_json', decide)
    orders=[]
    monkeypatch.setattr(lr,'ordered_revision',lambda *args: orders.append(args) or vid)
    assert lr.route_note(wb,cid,'asset_design',vid,'P01','核对')==vid
    assert len(inspected)==1 and orders[0][7]['expectedResponse']==response


def test_locked_writer_parameters_and_structured_conflict(episode):
    env, _, eid = episode
    wb=env.wb
    vid, _, record=note_setup(env,eid)
    expected={k:v for k,v in record.items() if k!='reportVersionId'}
    job=open_job(env,eid,vid,lr.NOTES,'P01','locked',whereIds=['lobster_platter'],expectedResponse=expected)
    def write(req):
        assert '专家已确定以下登记参数' in req.prompt
        return draft(req,productionNoteResponses=json.dumps([dict(expected,reason='擅自改理由')]))
    env.codex.script=[write,write]
    env.drain(job['runId'])
    with env.db() as db:
        run=dict(db.execute('SELECT r.*,t.stage task_stage FROM run r JOIN task t ON t.id=r.task_id WHERE r.id=?',(job['runId'],)).fetchone())
    assert run['status']=='failed'
    assert json.loads((wb.store.run_dir(run['id'])/'note-conflict.json').read_text())['id']=='P01'
    conflict=np.failed_registration(wb,run)
    assert conflict['id']=='P01' and conflict['version']==vid
    cid=run_record(env,eid,stage='asset_design',runId=run['id'])
    wb._continuous_cursor(cid,queue=[run['id']])
    count=len(env.codex.calls)
    with pytest.raises(UserChange):wb._continuous_execute(cid)
    cursor=wb._continuous_record(cid)['cursor']
    assert cursor['nextRepair']['noteKey']=='P01' and not cursor['queue']
    assert len(env.codex.calls)==count
    # A director pause prevents both classification-driven dispatch and expert calls.
    wb._continuous_update(cid,state='paused')
    with pytest.raises(Halt):wb._continuous_execute(cid,run['id'])
    assert len(env.codex.calls)==count


def test_expert_invalid_decision_has_bounded_attempts_and_wait(episode):
    env, _, eid=episode
    wb=env.wb
    vid, _, _=note_setup(env,eid)
    cid=run_record(env,eid,stage='asset_design')
    def invalid(req):return discussion(req,mode='record',whereIds=['lobster_platter'],reason='等待核验')
    env.codex.script=[invalid,invalid]
    with pytest.raises(Halt):lr.route_note(wb,cid,'asset_design',vid,'P01','尚未核验')
    state=wb._continuous_record(cid)
    assert state['state']=='waiting_external'
    block=state['cursor']['blocks'][0]
    assert block['cause']=='expert_validation'
    assert len(env.codex.calls)==2
    assert not wb._block_ready(block,block['at']+29,{}, {})
    assert wb._block_ready(block,block['at']+30,{}, {})
    block['lastTry']=block['at']
    assert not wb._block_ready(block,block['at']+59,{}, {block['id']:3})
    assert wb._block_ready(block,block['at']+60,{}, {block['id']:3})


def test_evidence_to_locked_writer_and_restart_reuses_receipts(episode):
    env, _, eid=episode
    wb=env.wb
    vid, _, record=note_setup(env,eid)
    expected={k:v for k,v in record.items() if k!='reportVersionId'}
    cid=run_record(env,eid,stage='asset_design')
    def respond(req):
        manifest=wb.run_manifest(req.run_id)['manifest']
        if manifest.get('judgmentKind')=='单条制作提醒核对':
            data=json.loads(sections(req.prompt)['judgment_materials'])
            if not data['inspectedSources']:
                key=next(r['key'] for r in data['evidenceCatalog'] if r['stage']=='script')
                return discussion(req, mode='inspect', whereIds=[], sourceKeys=[key], reason='核对相关剧本')
            return discussion(req,mode='record',whereIds=['lobster_platter'],reason='依正文登记',response=expected)
        assert manifest['localEdit']['expectedResponse']==expected
        return draft(req,productionNoteResponses=json.dumps([dict(expected,evidence=[dict(whereId='lobster_platter',quote='金属盘上的大龙虾')])]))
    env.codex.script=[respond]*3
    candidate=lr.route_note(wb,cid,'asset_design',vid,'P01','核对')
    row = wb._continuous_version(candidate)['productionNoteResponses'][0]
    assert row['status'] == 'applied' and row['reason'] == expected['reason']
    assert row['evidence'] == [dict(whereId='lobster_platter', quote='金属盘上的大龙虾')]
    assert len(env.codex.calls) == 2
    assert lr.route_note(wb,cid,'asset_design',vid,'P01','核对') == candidate
    assert len(env.codex.calls) == 2
    assert all('===== local_material' not in req.prompt for req in env.codex.calls)
    assert env.art(eid,'asset_design')['adopted_version_id']==vid


def test_new_director_evidence_invalidates_locked_material(episode):
    from workbench.errors import Conflict
    env, _, eid=episode
    wb=env.wb
    vid, report, record=note_setup(env,eid)
    expected={k:v for k,v in record.items() if k!='reportVersionId'}
    job=open_job(env,eid,vid,lr.NOTES,'P01','stale',whereIds=['lobster_platter'],expectedResponse=expected)
    updated=dict(report,productionNotes=[dict(id='P01',note='必须改用浅盘',sceneIds=['S01'])])
    env.save_adopt(eid,'stress',updated,'new-evidence')
    with env.db() as db:
        task=dict(db.execute('SELECT * FROM task WHERE id=(SELECT task_id FROM run WHERE id=?)',(job['runId'],)).fetchone())
        manifest=wb.run_manifest(job['runId'])['manifest']
        with pytest.raises(Conflict):lr.verify_material(wb,db,task,manifest,wb._continuous_version(vid))
    assert not env.codex.calls
    with env.db() as db:
        db.execute("UPDATE run SET status='failed',reason='局部修订依据已变化' WHERE id=?",(job['runId'],))
    cid=run_record(env,eid,stage='asset_design')
    wb._continuous_cursor(cid,queue=[job['runId']])
    with pytest.raises(UserChange):wb._continuous_execute(cid)
    repair=wb._continuous_record(cid)['cursor']['nextRepair']
    assert repair['noteKey']=='P01' and 'localEdit' not in repair
    assert not env.codex.calls


def test_visual_reminder_checks_selected_images_and_reuses_verified_receipt(episode, monkeypatch):
    from workbench import imagenotes
    from workbench.images import png_bytes

    env, pid, eid = episode
    wb = env.wb
    _, _, record = note_setup(env, eid)
    key = record['whereIds'][0]
    pending = dict(record, status='pending', reason='核对实图能否看见盘沿托住龙虾')
    design, _ = env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[pending]), 'await-image')
    cid = run_record(env, eid, stage='asset_design')

    def select(version, command):
        need = wb._need(eid, key)
        with env.db() as db:
            db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)', (need['id'], version))
        wb.adopt_asset_needs(eid, {key:dict(versionId=version, revision=need['revision'])}, command, continuous_id=cid)

    versions = [wb.register_asset(pid, '盘子', png_bytes(16,16,(n,0,0)), 'prop', episode_id=eid)['versionId']
                for n in (40,80,120)]
    def checks():
        with env.db() as db:
            basis = pn.context(db, eid)
        return basis['imageChecks'], pn.coverage_status('plan', {}, basis)['applied']

    rows, applied = checks()
    assert not rows[0]['verified'] and 'P01' not in applied
    select(versions[0], 'first')
    reviewed = []

    def expert(req):
        material = json.loads(sections(req.prompt)['judgment_materials'])
        reviewed.append(material['imageIds'])
        assert len(req.images) == 1
        if len(reviewed) == 1:
            return discussion(req, action='repair', finding='visible_defect', cardId=key, where='盘沿左侧', observed='盘沿断开悬空', expected='应为连续的实体盘沿', reason='修正断裂')
        return discussion(req, action='verified', reason='实图显示盘沿在龙虾腹部下方')

    def repair(cid_, eid_, review, entry):
        assert entry[0] == key and review['referenceCards'] == review['selected'] == {key:versions[0]}
        select(versions[1], 'local-repair')

    monkeypatch.setattr(wb, '_repair_review_image', repair)
    env.codex.script = [expert, expert, expert]
    imagenotes.verify(wb, cid, eid)
    assert reviewed == [[versions[0]], [versions[1]]] and 'P01' in checks()[1]
    assert wb._continuous_version(design)['productionNoteResponses'] == [pending]
    imagenotes.verify(wb, cid, eid)
    assert len(reviewed) == 2
    select(versions[2], 'new-image')
    assert 'P01' not in checks()[1]
    imagenotes.verify(wb, cid, eid)
    assert reviewed[-1] == [versions[2]] and len(reviewed) == 3


@pytest.mark.parametrize('has_previous_evidence',[False,True])
def test_dimensions_are_resolved_by_expert_without_dispatch(episode, monkeypatch, has_previous_evidence):
    from workbench import imagenotes
    from workbench.images import png_bytes

    env,pid,eid = episode
    wb = env.wb
    _,_,record = note_setup(env,eid)
    key = record['whereIds'][0]
    env.save_adopt(eid,'asset_design',dict(productionNoteResponses=[dict(record,status='pending',reason='盘柜无尺寸')]),'existing-note')
    cid = run_record(env,eid,stage='asset_design')
    vid = wb.register_asset(pid,'盘子',png_bytes(16,16,(42,0,0)),'prop',episode_id=eid)['versionId']
    need = wb._need(eid,key)
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],vid))
    wb.adopt_asset_needs(eid,{key:dict(versionId=vid,revision=need['revision'])},'select',continuous_id=cid)
    with env.db() as db:
        signature = pn.context(db,eid)['imageChecks'][0]['signature']
    if has_previous_evidence:
        wb._continuous_log(cid,'assets','fill_observation',signature,'尺寸仍无法实测',
                           dict(recordKind='note_evidence_image',noteId=record['id'],versionId=vid))
        old = dict(action='supplement',reason='无法证明柜内净空',prompt='再次绘制比例')
        wb._continuous_cursor(cid,judgmentReceipts={'素材提醒实图核验:'+signature:dict(result=old)})
    calls=[]
    def decide(req):
        material=json.loads(sections(req.prompt)['judgment_materials'])
        calls.append(material)
        if len(calls)==1:
            return discussion(req,action='supplement',reason='无尺寸',prompt='再画一张')
        return discussion(req,action='use_existing',reason='外观可用',limitation='净空未测',usage='沿用已有盘子，避开未确认的容纳示意')
    env.codex.script=[decide,decide]
    monkeypatch.setattr(wb,'create_batch',lambda *a,**kw:pytest.fail('不应派图'))
    monkeypatch.setattr(wb,'_repair_review_image',lambda *a,**kw:pytest.fail('不应返修'))
    imagenotes.verify(wb,cid,eid)
    imagenotes.verify(wb,cid,eid)
    assert len(calls)==2 and calls[0]['imageIds']==[vid]
    assert wb._need(eid,key)['adopted_version_id']==vid
    with env.db() as db:
        check=pn.context(db,eid)['imageChecks'][0]
        assert '净空未测' in check['resolved'] and not check['verified']
        assert record['id'] in pn.coverage_status('plan',{},pn.context(db,eid))['applied']


def test_resume_preupgrade_paid_repair_before_asking_for_any_new_work(episode,monkeypatch):
    from workbench import imagenotes
    from workbench.images import png_bytes

    env,pid,eid = episode
    wb = env.wb
    _,_,record = note_setup(env,eid)
    key = record['whereIds'][0]
    env.save_adopt(eid,'asset_design',dict(productionNoteResponses=[dict(record,status='pending',reason='核验比例')]),'legacy-note')
    cid = run_record(env,eid,stage='asset_design')
    original = wb.register_asset(pid,'烤盘',png_bytes(16,16,(30,0,0)),'prop',episode_id=eid)['versionId']
    need = wb._need(eid,key)
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],original))
    wb.adopt_asset_needs(eid,{key:dict(versionId=original,revision=need['revision'])},'first',continuous_id=cid)
    with env.db() as db:
        signature = pn.context(db,eid)['imageChecks'][0]['signature']
    old = dict(action='repair',cardId=key,reason='修正原卡边沿')
    wb._continuous_cursor(cid,judgmentReceipts={'素材提醒实图核验:'+signature:dict(result=old)})
    wb.save_system_image_channel(env.images.name)
    monkeypatch.setattr(wb,'_reviewed_image_prompt',lambda *_:'修正原卡边沿')
    inspect_result = wb._expert_rule_result
    def interrupt(*_args,**_kwargs):
        raise Halt()
    monkeypatch.setattr(wb,'_expert_rule_result',interrupt)
    review = dict(selected={key:original}, referenceCards={key:original}, actionProtocol=1,
                  noteCheck=signature, decisions={original:old})
    with pytest.raises(Halt):
        wb._repair_review_image(cid,eid,review,(key,[dict(where=key,text=old['reason'])]))
    [batch] = wb.episode_batches(eid)
    fixed = batch['requests'][0]['asset_version_id']
    assert fixed and wb._need(eid,key)['adopted_version_id'] == original
    monkeypatch.setattr(wb,'_expert_rule_result',inspect_result)
    def expert(req):
        material=json.loads(sections(req.prompt)['judgment_materials'])
        if 'returnedCandidate' in material:
            assert material['imageIds']==[original,fixed]
            return discussion(req,action='use_returned',versionId=fixed,reason='盘沿完整，采用已有候选')
        assert material['imageIds']==[fixed]
        return discussion(req,action='verified',reason='已核对实际返回的修订图')
    env.codex.script = [expert,expert]
    imagenotes.verify(wb,cid,eid)
    assert wb._need(eid,key)['adopted_version_id'] == fixed
    assert len(wb.episode_batches(eid)) == 1


@pytest.mark.parametrize('repairs',[1,2])
def test_board_grid_repair_reviews_only_its_named_shot_and_resumes(tmp_path,monkeypatch,repairs):
    from test_continuous_finishing import finishing_fixture
    from workbench import imagenotes
    from workbench.executors.fake import directed

    env,case,cid,_ = finishing_fixture(tmp_path)
    wb=env.wb
    eid=case['eid']
    plan=case['plan']
    plan['segments'][0]['strategy']='grid'
    plan_id,_=env.save_adopt(eid,'plan',plan,'local-grid')
    from workbench.stressrepairs import adopted
    with env.db() as db:
        base=adopted(db,eid)
        stamp=wb._continuous_user_stamp(db,eid,wb._continuous_record(cid)['cursor']['ownedRuns'])
    wb._continuous_cursor(cid,stage='plan',progressStage='plan',base=base,userStamp=stamp,pendingUserChange=False)
    monkeypatch.setattr(imagenotes,'verify',lambda *_:pytest.fail('08 触发了 07 素材核验'))
    grids=wb._grid_artwork(cid,eid,plan_id)
    shots=[s['id'] for s in plan['shots'] if s['segment']=='G01']
    reviews=[]
    def expert(req):
        material=json.loads(sections(req.prompt)['judgment_materials'])
        reviews.append([s['id'] for s in material['shots']])
        if len(reviews)<=repairs:
            return discussion(req,I1=dict(action='repair',shotIds=shots[:1],reason='只修第一镜遮挡，柜体沿用原布局'))
        return discussion(req,I1=dict(action='use',reason='修改处已与该镜头相符'))
    def dispatch(req):
        if '第一张是本段九宫格' in req.prompt:return expert(req)
        return directed(req,'codex')
    env.codex.script=[dispatch]*20
    before=env.images.sent
    wb._review_board_grids(cid,eid,plan_id,grids)
    current=wb._continuous_record(cid)['cursor']['gridArtwork']
    assert current['G01']['versionId']!=grids['G01']['versionId']
    wb._review_board_grids(cid,eid,plan_id,current)
    assert reviews==[shots,shots[:1]] and env.images.sent==before+repairs
    from workbench.effectiveversions import grid_locked
    with env.db() as db:
        assert grid_locked(wb,db,eid,'G01',current['G01']['versionId']) is (repairs==2)
    with env.db() as db:
        for req in env.codex.calls:
            if '第一张是本段九宫格' in req.prompt or req.purpose=='image_assess' and '只核对以下镜头' in req.prompt:
                assert db.execute('select t.stage from run r join task t on t.id=r.task_id where r.id=?',(req.run_id,)).fetchone()[0]=='plan'


def test_legacy_board_scene_repair_preserves_the_07_source_and_director_choice(episode):
    from workbench.images import png_bytes
    from workbench.worksheet import board_source_rows

    env,pid,eid=episode
    wb=env.wb
    base,_,note=note_setup(env,eid)
    key=note['whereIds'][0]
    doc=wb._continuous_version(base)
    assets=[dict(a,kind='scene') if a['id']==key else a for a in doc['assets']]
    env.save_adopt(eid,'asset_design',dict(assets=assets,productionNoteResponses=[
        dict(note,status='pending',reason='看已采用的厨房图')]),'pending-layout')
    cid=run_record(env,eid,stage='asset_design',progressStage='plan')
    versions=[wb.register_asset(pid,'厨房',png_bytes(16,16,(value,0,0)),'scene',episode_id=eid)['versionId']
              for value in (30,60)]
    original,changed=versions
    def adopt(version,command,owner):
        row=wb._need(eid,key)
        with env.db() as db:
            db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)',(row['id'],version))
        wb.adopt_asset_needs(eid,{key:dict(versionId=version,revision=row['revision'])},command,continuous_id=owner)
    adopt(original,'07-layout',cid)
    with env.db() as db:check=pn.context(db,eid)['imageChecks'][0]
    wb._continuous_log(cid,'assets','fill_observation',check['signature'],'保留高柜，镜头安排蹲藏',
                       dict(noteId=note['id'],images={key:original},recordKind='image_note_disposition'))
    ruling=wb.create_task(eid,'plan','核对本镜用图',discussion_only=True,
        workspace_revision=env.art(eid,'plan')['revision'],command_id='legacy-board-ruling')
    adopt(changed,f'{cid}:repair-adopt:{key}:{changed}',cid)
    wb._continuous_cursor(cid,episodeImageReview=dict(selected={key:original},runId='legacy-review'),
        judgmentReceipts={'选图决定:legacy-review':dict(runId=ruling['runId'])},reviewReplacements={original:changed})
    def board_image():
        return next(r['adopted_version_id'] for r in board_source_rows(wb,eid) if r['need_key']==key)
    assert board_image()==original and wb._need(eid,key)['adopted_version_id']==changed
    with env.db() as db:assert pn.context(db,eid)['imageChecks'][0]['resolved']=='保留高柜，镜头安排蹲藏'
    adopt(changed,'director-explicit',None)
    assert board_image()==changed
    with env.db() as db:assert not pn.context(db,eid)['imageChecks'][0]['resolved']


def test_07_card_conflict_rejected_and_batch_reminders_update_without_body_rewrite(episode):
    from test_stress_repairs import discussion
    from workbench.db import transaction
    from workbench.executors.fake import directed, draft

    env, _, eid = episode
    wb = env.wb
    # Create a stress report with two production notes (P01, P02) and an asset_design with two cards.
    report_id, _ = env.save_adopt(eid, 'stress', dict(
        scope='01–05', retelling='复述', diagnosis='诊断', issues=[], options=[],
        productionNotes=[
            dict(id='P01', sceneIds=['S01'], note='检查第一张卡实图'),
            dict(id='P02', sceneIds=['S01'], note='检查第二张卡实图'),
        ],
    ), 'stress-two-notes')
    base_doc = dict(
        strategy='lightweight',
        assets=[
            dict(id='card-a', title='卡A', kind='prop', sceneIds=['S01'], description='道具A', imagePrompt='prop A', evidenceStatus='planned', dependsOn=[]),
            dict(id='card-b', title='卡B', kind='prop', sceneIds=['S01'], description='道具B', imagePrompt='prop B', evidenceStatus='planned', dependsOn=[]),
        ],
        productionNoteResponses=[
            dict(id='P01', owner='asset_design', status='applied', whereIds=['card-a'], reason='已登记A', reportVersionId=report_id),
            dict(id='P02', owner='asset_design', status='applied', whereIds=['card-b'], reason='已登记B', reportVersionId=report_id),
        ],
        notes='',
    )
    art = env.art(eid, 'asset_design')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], base_doc, 'asset-two-cards')['versionId']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=NULL WHERE episode_id=? AND stage IN ('asset_design','plan','prompts','publish')", (eid,))
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    with transaction(wb.db_path) as db:
        db.execute("UPDATE continuous_run SET target_stage='asset_design' WHERE id=?", (cid,))

    ruling_calls = []
    writer_scopes = []

    def respond(req):
        m = wb.run_manifest(req.run_id)['manifest']
        kind = m.get('judgmentKind')
        if kind == '单条制作提醒核对':
            nid = 'P01' if '"P01"' in req.prompt else 'P02'
            card = 'card-a' if nid == 'P01' else 'card-b'
            resp = dict(id=nid, owner='asset_design', status='pending', whereIds=[card], reason='待实图核验')
            return discussion(req, dict(mode='record', whereIds=[card], reason='待实图核验', response=resp))
        if kind in ('采用决定', '返修验收') and m['stage'] == 'asset_design':
            ruling_calls.append(kind)
            if len(ruling_calls) == 1:
                # Conflicting assetIds vs localEdit must be rejected at ruling time.
                return discussion(req, dict(
                    action='revise', reason='冲突测试',
                    assetIds=['card-a'], localEdit=dict(field='assets', id='card-b'),
                ))
            if len(ruling_calls) == 2:
                # Batch multi-reminder update (like E54/E51) must pass and avoid body rewrites.
                return discussion(req, dict(
                    action='revise', reason='仅将 P01、P02 改为 pending 待实图核验，不改正文',
                    localEdit=[
                        dict(field='productionNoteResponses', id='P01', whereIds=['card-a'],
                             expectedResponse=dict(id='P01', owner='asset_design', status='pending', whereIds=['card-a'], reason='待卡A实图核验')),
                        dict(field='productionNoteResponses', id='P02', whereIds=['card-b'],
                             expectedResponse=dict(id='P02', owner='asset_design', status='pending', whereIds=['card-b'], reason='待卡B实图核验')),
                    ],
                ))
            return discussion(req, dict(action='adopt', reason='提醒已全部改为 pending'))
        if m['stage'] == 'asset_design' and m.get('localEdit'):
            le = m['localEdit']
            writer_scopes.append((le['field'], le['id']))
            exp = le['expectedResponse']
            return draft(req, productionNoteResponses=json.dumps([exp], ensure_ascii=False))
        return directed(req, m['provider'])

    from workbench.continuous import UserChange
    for executor in wb.executors.values():
        executor.script = [respond] * 25
    with pytest.raises(UserChange):
        wb._continuous_adopt(cid, 'asset_design', vid)
    done = wb._advance_continuous(cid)
    assert done['state'] == 'done', done['reason']
    assert len(ruling_calls) == 2  # Conflicting scope rejected, corrected registration accepted.
    assert writer_scopes == []
    adopted = wb._continuous_version(env.art(eid, 'asset_design')['adopted_version_id'])
    assert adopted['assets'] == base_doc['assets']
    by_note = {r['id']: r for r in adopted['productionNoteResponses']}
    assert by_note['P01']['status'] == 'pending' and by_note['P02']['status'] == 'pending'


def test_coarse_results_resolves_shortcodes_and_rejects_typo():
    from workbench.errors import Rejected
    from workbench.imageassess import coarse_results
    from workbench.shortcodes import build_map

    vids = ['0c035018-1fe1-4b96-88b8-f76586d0f4b2', 'de6fafbd-cad6-4db9-85c8-85d317268a14']
    cmap, _ = build_map(vids, prefix='I')
    parsed = coarse_results(
        [dict(versionId='I1', verdict='usable'), dict(versionId='I2', verdict='usable')],
        vids, cmap,
    )
    assert [p['versionId'] for p in parsed] == vids
    with pytest.raises(Rejected):
        coarse_results(
            [dict(versionId=vids[0], verdict='usable'), dict(versionId='de6fafbd-cad-4db9-85c8-85d317268a14', verdict='usable')],
            vids, cmap,
        )



def _e51_fixture(tmp_path, window_note='待实图核验画面无中文'):
    from helpers import Env
    from test_continuous_wake import run_record
    from workbench.db import transaction

    env = Env(tmp_path)
    wb = env.wb
    case = env.full_episode(segments={'S01': [4000]}, deliver=False)
    eid = case['eid']
    stress_vid, _ = env.save_adopt(eid, 'stress', dict(
        retelling='MILO 抢观鸟位', scope='本集', diagnosis='成立', issues=[], options=[],
        productionNotes=[
            dict(id='P02', sceneIds=['场01'], note='待实图核验主鸟特征'),
            dict(id='P05', sceneIds=['场01'], note='待实图核验女主人与邻居外观'),
            dict(id='P09', sceneIds=['场01'], note=window_note),
        ],
    ), 'stress-e51')

    seven_cards = [
        'main_bird_identity', 'woman_costume_c01', 'neighbor_identity',
        'scene_bird_window', 'prop_feeder', 'prop_tray', 'prop_mat',
    ]
    all_cards = seven_cards + ['scene_living_room']
    base_doc = dict(
        strategy='lightweight',
        assets=[
            dict(id=cid_name, title=cid_name, kind='scene' if cid_name.startswith('scene_') else 'prop',
                 sceneIds=['场01'], description=f'desc-{cid_name}', imagePrompt=f'prompt-{cid_name}',
                 evidenceStatus='planned', dependsOn=[])
            for cid_name in all_cards
        ],
        productionNoteResponses=[
            dict(id='P02', reportVersionId=stress_vid, owner='asset_design', status='applied', whereIds=['main_bird_identity'], reason='旧登记'),
            dict(id='P05', reportVersionId=stress_vid, owner='asset_design', status='applied', whereIds=['woman_costume_c01', 'neighbor_identity'], reason='旧登记'),
            dict(id='P09', reportVersionId=stress_vid, owner='asset_design', status='applied', whereIds=seven_cards, reason='旧登记'),
        ],
        notes='',
    )
    art = env.art(eid, 'asset_design')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], base_doc, 'e51-r01')['versionId']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=NULL WHERE episode_id=? AND stage IN ('asset_design','plan','prompts','publish')", (eid,))
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    with transaction(wb.db_path) as db:
        db.execute("UPDATE continuous_run SET target_stage='asset_design' WHERE id=?", (cid,))
    return env, wb, eid, cid, vid, seven_cards, base_doc


def test_e51_case1_reminder_only_mentioning_seven_cards_dispatches_zero_asset_writes(tmp_path):
    from test_image_assess import reply
    from workbench.continuous import UserChange
    from workbench.executors.fake import directed

    env, wb, eid, cid, vid, seven_cards, base_doc = _e51_fixture(tmp_path)
    p02_resp = dict(id='P02', owner='asset_design', status='pending', whereIds=['main_bird_identity'], reason='待主鸟实图核验')
    p05_resp = dict(id='P05', owner='asset_design', status='pending', whereIds=['woman_costume_c01', 'neighbor_identity'], reason='待人像实图核验')
    p09_resp = dict(id='P09', owner='asset_design', status='pending', whereIds=seven_cards, reason='待无中文实图核验')

    ruling_calls = []
    writer_scopes = []

    def respond(req):
        m = wb.run_manifest(req.run_id)['manifest']
        kind = m.get('judgmentKind')
        if kind == '单条制作提醒核对':
            for nid, resp in (('P02', p02_resp), ('P05', p05_resp), ('P09', p09_resp)):
                if f'"{nid}"' in req.prompt:
                    return reply(dict(mode='record', whereIds=resp['whereIds'], reason=resp['reason'], response=resp))(req)
        if kind in ('采用决定', '返修验收') and m['stage'] == 'asset_design':
            ruling_calls.append(req.prompt)
            if len(ruling_calls) == 1:
                return reply(dict(
                    action='revise',
                    reason='将制作提醒 P02、P05、P09 改为待实图核验。仅修改提醒登记，不涉及正文。',
                    assetIds=seven_cards,
                    reminderEdits=[
                        dict(field='productionNoteResponses', id='P02', whereIds=['main_bird_identity'], expectedResponse=p02_resp),
                        dict(field='productionNoteResponses', id='P05', whereIds=['woman_costume_c01', 'neighbor_identity'], expectedResponse=p05_resp),
                        dict(field='productionNoteResponses', id='P09', whereIds=seven_cards, expectedResponse=p09_resp),
                    ],
                ))(req)
            if len(ruling_calls) == 2:
                return reply(dict(
                    action='revise',
                    reason='仅修改提醒登记，不涉及正文。将 P02、P05、P09 改为 pending。',
                    reminderEdits=[
                        dict(field='productionNoteResponses', id='P02', whereIds=['main_bird_identity'], expectedResponse=p02_resp),
                        dict(field='productionNoteResponses', id='P05', whereIds=['woman_costume_c01', 'neighbor_identity'], expectedResponse=p05_resp),
                        dict(field='productionNoteResponses', id='P09', whereIds=seven_cards, expectedResponse=p09_resp),
                    ],
                ))(req)
            return reply(dict(action='adopt', reason='提醒全部改为 pending，正文未动'))(req)
        if m['stage'] == 'asset_design' and m.get('localEdit'):
            le = m['localEdit']
            writer_scopes.append((le['field'], le['id']))
            exp = le['expectedResponse']
            return draft(req, productionNoteResponses=json.dumps([exp], ensure_ascii=False))
        return directed(req, m['provider'])

    for executor in wb.executors.values():
        executor.script = [respond] * 25
    before=len(env.codex.calls)+len(env.ag.calls),env.images.sent
    with pytest.raises(UserChange):
        wb._continuous_adopt(cid, 'asset_design', vid)
    done = wb._advance_continuous(cid)
    assert done['state'] == 'done', done['reason']
    assert len(ruling_calls) == 1
    assert (len(env.codex.calls)+len(env.ag.calls),env.images.sent)==(before[0]+1,before[1])
    assert writer_scopes == []
    adopted = wb._continuous_version(env.art(eid, 'asset_design')['adopted_version_id'])
    assert adopted['assets'] == base_doc['assets']
    by_note = {r['id']: r for r in adopted['productionNoteResponses']}
    assert all(by_note[k]['status'] == 'pending' for k in ('P02', 'P05', 'P09'))
    for expected in (p02_resp,p05_resp,p09_resp):
        original = by_note[expected['id']]
        assert all(original[k]==expected[k] for k in ('owner','whereIds','reason'))
    def counters():
        with env.db() as db:
            return (db.execute('SELECT count(*) FROM task').fetchone()[0],len(env.codex.calls),
                    len(env.ag.calls),env.images.sent,len(env.art(eid,'asset_design')['versions']))
    saved=counters()
    wb._expert_repair_step(cid)
    assert counters()==saved


def test_e51_case2_misplaced_asset_in_reminder_list_never_spills_to_unrelated_scene_cards(tmp_path):
    from test_image_assess import reply
    from workbench.continuous import Halt
    from workbench.executors.fake import directed

    env, wb, eid, cid, vid, seven_cards, base_doc = _e51_fixture(tmp_path)
    p02_resp = dict(id='P02', owner='asset_design', status='pending', whereIds=['main_bird_identity'], reason='待主鸟实图核验')
    p05_resp = dict(id='P05', owner='asset_design', status='pending', whereIds=['woman_costume_c01', 'neighbor_identity'], reason='待人像实图核验')
    p09_resp = dict(id='P09', owner='asset_design', status='pending', whereIds=seven_cards, reason='待无中文实图核验')

    ruling_calls = []
    writer_scopes = []
    locator_calls = []

    def respond(req):
        m = wb.run_manifest(req.run_id)['manifest']
        kind = m.get('judgmentKind')
        if kind == '当前稿局部定位':
            locator_calls.append(req.prompt)
        if kind == '单条制作提醒核对':
            for nid, resp in (('P02', p02_resp), ('P05', p05_resp), ('P09', p09_resp)):
                if f'"{nid}"' in req.prompt:
                    return reply(dict(mode='record', whereIds=resp['whereIds'], reason=resp['reason'], response=resp))(req)
        if kind in ('采用决定', '返修验收') and m['stage'] == 'asset_design':
            ruling_calls.append(req.prompt)
            if len(ruling_calls) == 1:
                # Asset card misplaced inside reminderEdits -> rejected in ruling validation.
                return reply(dict(
                    action='revise',
                    reason='改提醒并把邻居卡设为关键视觉',
                    reminderEdits=[
                        dict(field='productionNoteResponses', id='P02', whereIds=['main_bird_identity'], expectedResponse=p02_resp),
                        dict(field='assets', id='neighbor_identity', expectedResponse=dict(keyVisual=True)),
                    ],
                ))(req)
            # Asset card inside localEdit list carrying reminder-only expectedResponse -> rejected in ruling validation.
            return reply(dict(
                action='revise',
                reason='改提醒并把邻居卡设为关键视觉',
                localEdit=[
                    dict(field='productionNoteResponses', id='P02', whereIds=['main_bird_identity'], expectedResponse=p02_resp),
                    dict(field='assets', id='neighbor_identity', expectedResponse=dict(keyVisual=True)),
                ],
            ))(req)
        if m['stage'] == 'asset_design':
            writer_scopes.append(m.get('localEdit') or m.get('manuscriptScope') or 'unscoped')
        return directed(req, m['provider'])

    for executor in wb.executors.values():
        executor.script = [respond] * 15
    before_versions = len(env.art(eid, 'asset_design')['versions'])
    with pytest.raises(Halt):
        wb._continuous_adopt(cid, 'asset_design', vid)
    rec = wb._continuous_record(cid)
    assert rec['state'] == 'waiting_external'
    assert '不派发内容返修' in rec['reason']
    assert 'expectedResponse' in rec['reason']
    assert len(ruling_calls) == 2
    assert locator_calls == []
    assert writer_scopes == []
    assert len(env.art(eid, 'asset_design')['versions']) == before_versions


@pytest.mark.parametrize('window_note,expected', [
    ('待实图核验画面无中文', []),
    ('窗扇开口位置正确且画面无中文', ['P09']),
    ('窗扇开口位置正确', ['P09']),
])
def test_e51_window_seventh_candidate_excluded_from_mixed_and_locked_reviews(tmp_path, window_note, expected):
    from workbench import imagenotes

    env, wb, eid, cid, base, cards, doc = _e51_fixture(tmp_path, window_note)
    window = 'scene_bird_window'
    remaining = [k for k in cards if k != window][:5]
    responses = [dict(r) for r in doc['productionNoteResponses']]
    for r in responses:
        if r['id'] in ('P09', 'P02'):
            r.update(status='pending', whereIds=[window, *remaining] if r['id']=='P09' else [window],
                     reason='只核对可见英文文字' if not expected or r['id']=='P02' else window_note)
    art = env.art(eid,'asset_design')
    vid = wb.save_manual(art['id'], None, dict(doc, productionNoteResponses=responses), 'mixed-note')['versionId']
    wb.adopt(art['id'],vid,None,'select-mixed')
    selected = {}
    history = []
    for key in [window]*7 + remaining:
        n = len(history)
        target = dict(name=key, category='scene' if key==window else 'prop')
        if key in selected:
            target['assetId'] = wb.asset_version(selected[key])['asset_id']
        order = wb.create_batch(eid,'fake-image','generate',[dict(prompt=f'{key} {n}',target=target)],'64x64')
        wb.authorize_batch(order['batchId'],order['summaryHash'],f'authorize-{n}')
        receipt = wb.execute_batch(order['batchId'])['requests'][0]
        image = receipt['asset_version_id']
        need = wb._need(eid,key)
        with env.db() as db:
            db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],image))
        if n != 6:
            selected[key] = image
            wb.adopt_asset_needs(eid,{key:dict(versionId=image,revision=need['revision'])},f'choose-{n}',continuous_id=cid)
        history.append(image)

    seen = []
    def inspect(req):
        packet = json.loads(sections(req.prompt)['judgment_materials'])
        seen.append(packet['note']['id'])
        assert packet['imageIds'] == [selected[key] for key in remaining]
        assert [item['card']['id'] for item in packet['cards']] == remaining
        assert history[6] not in req.prompt and 'returnedCandidate' not in packet
        assert packet['note']['note'] == packet['requirement'] == '窗扇开口位置正确'
        assert '无中文' not in json.dumps(packet, ensure_ascii=False)
        return discussion(req, action='verified',reason='五张采用图的窗扇开口位置正确')
    env.codex.script = [inspect]
    sent = env.images.sent
    calls = len(env.codex.calls)
    # Consume the director edit made while constructing the historical fixture.
    with pytest.raises(UserChange):
        wb._continuous_checkpoint(cid)
    imagenotes.verify(wb,cid,eid)
    assert seen == expected and len(env.codex.calls)==calls+len(expected)
    imagenotes.verify(wb,cid,eid)
    assert len(env.codex.calls)==calls+len(expected) and env.images.sent==sent
    assert wb._need(eid,window)['adopted_version_id']==history[5]
    with env.db() as db:
        resolved = {item['id']:item for item in pn.context(db,eid)['imageChecks']}
    assert resolved['P09']['resolved'] and not resolved['P09']['verified']
    assert resolved['P02']['detail']['lockedCards'] == [window]
    assert wb._continuous_version(vid)['productionNoteResponses'] == responses


@pytest.mark.parametrize('director', [False, True])
@pytest.mark.parametrize('long_history',[False,True])
def test_e51_same_history_director_save_opens_only_one_new_round(tmp_path, director, long_history):
    from workbench.db import transaction
    from workbench.effectiveversions import manuscripts
    env,wb,eid,cid,base,cards,doc=_e51_fixture(tmp_path)
    art=env.art(eid,'asset_design')
    def historic_ai(parent, number):
        job=wb.create_task(eid,'asset_design','只改托盘卡',base_version_id=parent,
                           local_edit=dict(field='assets',id='prop_tray'))
        with transaction(wb.db_path) as db:
            result=wb._new_version(db,art['id'],parent,'ai',dict(doc,notes=str(number)),
                                   run_id=job['runId'],continuous_id=cid)
            wb._finish(job['runId'],'succeeded',db=db)
        return result
    before=[]
    with env.db() as db:
        base_no=db.execute('SELECT display_no FROM version WHERE id=?',(base,)).fetchone()[0]
    for number in range(8-base_no if long_history else 3):
        before.append(historic_ai(before[-1] if before else base,number))
    if director:
        manual=wb.save_manual(art['id'],before[-1],dict(notes='恢复完整稿'),'director-restored')['versionId']
    else:
        with transaction(wb.db_path) as db:
            manual=wb._new_version(db,art['id'],before[-1],'manual',dict(doc,notes='恢复完整稿'))
    after=[]
    for number in range(10,15 if long_history else 11):
        after.append(historic_ai(after[-1] if after else manual,number))
    calls=sum(len(e.calls) for e in wb.executors.values() if hasattr(e,'calls'))
    with env.db() as db:
        start,valid=manuscripts(wb,db,art)
    assert start==(manual if director else base)
    assert valid==(after if director else before+after)
    assert (len(valid)>=3) is (long_history or not director)
    if long_history:
        with env.db() as db:
            assert [db.execute('SELECT display_no FROM version WHERE id=?',(v,)).fetchone()[0] for v in (manual,after[-1])]==[9,14]
        with transaction(wb.db_path) as db:
            db.execute('UPDATE artifact SET adopted_version_id=? WHERE id=?',(after[-1],art['id']))
        for _ in range(2):
            assert wb._release_effective_manuscript(cid,env.art(eid,'asset_design'))
        assert wb.adoption_gate(after[-1])['effectiveRelease']['validVersions']==valid
    assert calls==sum(len(e.calls) for e in wb.executors.values() if hasattr(e,'calls'))
