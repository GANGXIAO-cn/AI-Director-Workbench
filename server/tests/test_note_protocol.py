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
    assert np.response_errors('asset_design', 'P01', dict(response, status='pending'), doc, basis)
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
    assert wb._continuous_version(candidate)['productionNoteResponses'][0]['reason']==expected['reason']
    calls=len(env.codex.calls)
    # The persisted judgment and writer command are reused after re-entering the step.
    assert lr.route_note(wb,cid,'asset_design',vid,'P01','核对')==candidate
    assert len(env.codex.calls)==calls
    assert sum('===== local_material' in req.prompt for req in env.codex.calls)==1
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
