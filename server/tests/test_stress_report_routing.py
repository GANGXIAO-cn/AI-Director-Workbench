"""Report acceptance, author corrections and interrupted legacy dispatches."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_stress_repairs import discussion
from workbench.db import dumps, transaction
from workbench.executors.fake import directed, draft, sections
from workbench.service import Workbench
from workbench.stressrouting import complete_diagnosis


def test_pending_spec_respects_topic_and_review_evidence(tmp_path):
    env = Env(tmp_path)
    pid, _ = env.new_episode()
    tid = env.wb.add_topic(pid, '短01', '压路机抄近路', runtime=dict(form='短篇',minSeconds=60,maxSeconds=80))['topicId']
    kickoff = dict(topic_id=tid, spec=dict(targetDuration='story_driven'))
    with env.db() as db:
        result = complete_diagnosis(db, kickoff, '五场文字预算共78秒。')
        assert '78秒' in result and '未指定硬性目标秒数' in result and '作品形态' not in result
        assert complete_diagnosis(db, kickoff, result) == result
        kickoff['spec']['targetDuration'] = 'over_60'
        assert complete_diagnosis(db, kickoff, '已核对预算') == '已核对预算'
        kickoff['topic_id'] = None
        assert '开工规格未单列作品形态' in complete_diagnosis(db, kickoff, '已核对预算')


def prepare(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    env.save_adopt(eid, 'script', dict(scenes=[dict(id='场01',heading='夜',action='巡店员检查门锁。')]), 'script')
    env.wb.open_stage(eid, 'stress')
    cid = run_record(env,eid)
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE continuous_run SET target_stage='stress' WHERE id=?", (cid,))
    return env,eid,cid


def report(req):
    issue=dict(id='I2',stage='05',severity='blocking',evidence='巡店员检查门锁',problem='开锁动作缺少交接')
    option=dict(issueId='I2',changesCore=False,proposal='先交接钥匙',repairScope='场01')
    story_issue=dict(id='I1',stage='01',severity='blocking',evidence='巡店',problem='梗概缺少交接动作')
    story_option=dict(issueId='I1',changesCore=False,proposal='梗概补上交接',repairScope='梗概')
    return draft(req, scope='01–05',retelling='巡店',diagnosis='钥匙来源',issues=json.dumps([story_issue,issue]),
                 options=json.dumps([story_option,option]),productionNotes='[]')


@pytest.mark.parametrize('decide_now',[False,True])
def test_legacy_paused_writer_returns_to_manuscripts(tmp_path,decide_now):
    env,eid,cid=prepare(tmp_path)
    wb=env.wb
    # Populate the pre-upgrade command ledger without exercising the new report limit.
    for executor in wb.executors.values():
        executor.script = [report]*20
    for n in range(9):
        job=wb.create_task(eid,'stress','诊断钥匙来源',creation_role='review',
            executor=dict(create=wb.episode_view(eid)['kickoff']['executor_plan']['review']),
            command_id=f'{cid}:ordered-repair:legacy-{n}')
        if n<8:
            env.drain(job['runId'])
    with transaction(wb.db_path) as db:
        runs=[r[0] for r in db.execute("SELECT json_extract(result,'$.runId') FROM command WHERE command_id GLOB ?",(cid+':ordered-repair:*',))]
        wb._finish(job['runId'],'stopped',reason='用户停止',db=db)
        c=wb._continuous_record(cid)['cursor']
        c.update(stage='stress',phase='draft',runId=runs[-1],queue=[runs[-1]],ownedRuns=runs,
                 pause_requested=True,stressReports=0,pendingUserChange=False)
        c['userStamp']=wb._continuous_user_stamp(db,eid,runs)
        db.execute("UPDATE continuous_run SET cursor=?,state='paused',pause_requested=1 WHERE id=?",(dumps(c),cid))
    wb=env.wb=Workbench(env.wb.store.root,env.wb.executors)
    assert wb.restart_continuous_runs()==[]
    scopes=[]
    story_acceptances=[]
    choices=[dict(issueId='I1',optionIndex=0,reason='补上交接动作'),
             dict(issueId='I2',optionIndex=0,alsoStages=['04'],reason='同步场01')]
    separate=[]
    def respond(req):
        m=wb.run_manifest(req.run_id)['manifest']
        kind=m.get('judgmentKind')
        if kind=='返修验收' and m['stage']=='story':
            material=json.loads(sections(req.prompt)['judgment_materials'])
            assert '梗概补上交接' in material['repairInstruction']
            assert 'I2' not in material['repairInstruction']
            assert 'synopsis' in material['changes']
            story_acceptances.append(req.run_id)
        if kind=='采用决定' and m['stage']=='stress':
            answer=dict(action='adopt',reason='诊断可用，I2 的钥匙交接同步04场01和05场01')
            if decide_now:
                answer['issueDecisions']=choices
            return discussion(req,answer)
        if kind=='故事审查处理决定':
            assert '同步04场01' in req.prompt
            separate.append(kind)
            return discussion(req,choices)
        step=m.get('repairStep',{})
        if step:
            scope=next(i for i in m['inputs'] if i['role']=='repair_scope')
            scope=json.loads(wb.store.read_blob(scope['sha256']))
            by_id={i['id']:i for i in scope['issues']}
            if step['stage']=='story':
                assert set(by_id)=={'I1'}
            if step['stage'] in ('treatment','script','stress'):
                assert by_id['I2']['option']['proposal']=='先交接钥匙'
                assert 'alsoStages' not in by_id['I2'] and step['stage'] in ('script','stress')
            scopes.append((step['stage'],step['action']))
            if step['action']=='verify':
                for stage in ('script',):
                    art=env.art(eid,stage)
                    adopted=next(v for v in art['versions'] if v['id']==art['adopted_version_id'])
                    assert '交接钥匙' in json.dumps(adopted['content'],ensure_ascii=False)
                return discussion(req,[dict(id=i,status='已解决',note='已核对交接动作') for i in step['keys']])
            art=env.art(eid,step['stage'])
            current=next(v['content'] for v in art['versions'] if v['id']==art['adopted_version_id'])
            if step['stage']=='story':
                return draft(req,synopsis=current['synopsis']+' 巡店员先交接钥匙。')
            if step['stage']=='characters':
                return discussion(req,[dict(id=i,note='角色无变化',quote=current['characters'][0]['name']) for i in step['keys']])
            field='event' if step['stage']=='treatment' else 'action'
            current['scenes'][0][field]+=' 巡店员先交接钥匙。'
            full=draft(req,scenes=json.dumps(current['scenes'],ensure_ascii=False))
            if step['action']=='check':
                full.update(reply='',directorRequest=m['stageDialogue']['request'])
            return full
        return directed(req,'codex')
    for executor in wb.executors.values():
        executor.script = [respond]*60
    result=wb.resume_continuous(cid,'resume')
    assert result['state']=='done',result['reason']
    assert scopes==[('script','revise'),('stress','verify')]
    assert len(separate)==(0 if decide_now else 1)
    assert len(env.art(eid,'story')['versions'])==1 and not story_acceptances
    assert result['cursor']['stressReports']==9  # eight drafts plus the stopped dispatch
    assert len(env.art(eid,'stress')['versions'])==8
    assert len(wb.stress_worklist(eid)['plans'])==1
    assert wb.resume_continuous(cid,'resume')['state']=='done'
    assert len(wb.stress_worklist(eid)['plans'])==1


@pytest.mark.parametrize('returns',[1,3])
def test_report_errors_stay_with_reviewer(tmp_path,returns):
    env,eid,cid=prepare(tmp_path)
    wb=env.wb
    upstream={a['stage']:a['adopted_version_id'] for a in wb.episode_view(eid)['artifacts'] if a['stage']!='stress'}
    seen=[]
    def respond(req):
        m=wb.run_manifest(req.run_id)['manifest']
        kind=m.get('judgmentKind')
        if kind=='采用决定' and m['stage']=='stress':
            seen.append(wb._continuous_record(cid)['cursor']['stressReports'])
            if len(seen)<=returns:
                return discussion(req,dict(action='revise_report',reason='更正报告内对开门事件的诊断',reportFields=['diagnosis']))
            return discussion(req,dict(action='adopt',reason='报告准确'))
        if kind=='06诊断勘误':
            assert m['contextProfile']=='bounded_judgment'
            return discussion(req,dict(diagnosis='本轮专家点名的诊断已订正'))
        if returns==3 and m['stage']=='stress' and m.get('repairDecision'):
            return draft(req,diagnosis='旧版报告\n\n待导演确认：作品形态未写明，时长预算待确认')
        if returns==1 and m['stage']=='stress':
            if kind=='故事审查处理决定':
                return discussion(req,[dict(issueId=k,waive=True,reason='专家已核实前文交接动作') for k in ('I1','I2')])
            if not kind and not m.get('repairDecision'):
                return report(req)
            if m.get('repairDecision'):
                # The reviewer sent extra fields. Only diagnosis was commissioned.
                return draft(req,diagnosis='已订正诊断',issues='[]',options='[]',notes='越界改动')
        return directed(req,m['provider'])
    for executor in wb.executors.values():
        executor.script = [respond]*50
    result=wb._advance_continuous(cid)
    assert result['state']=='done',result['reason']
    assert seen==[1]*(returns+1)
    assert result['cursor']['stressReports']==1
    assert not wb.stress_worklist(eid)['plans']
    old,*revisions=env.art(eid,'stress')['versions']
    for new in revisions:
        assert {k:v for k,v in old['content'].items() if k!='diagnosis'}=={k:v for k,v in new['content'].items() if k!='diagnosis'}
        assert new['content']['diagnosis'].startswith('本轮专家点名的诊断已订正')
    assert upstream=={a['stage']:a['adopted_version_id'] for a in wb.episode_view(eid)['artifacts'] if a['stage']!='stress'}


@pytest.mark.parametrize('interrupt_at',['dispatch','adoption'])
def test_restart_after_committing_one_report(tmp_path,monkeypatch,interrupt_at):
    from workbench.continuous import RunWait

    env,eid,cid=prepare(tmp_path)
    wb=env.wb
    stopped=[]
    if interrupt_at=='dispatch':
        update=wb._continuous_cursor
        def interrupt(cid,**changes):
            if 'taskId' in changes and wb._continuous_record(cid)['cursor'].get('stressReports')==1 and not stopped:
                stopped.append(True)
                raise RunWait()
            return update(cid,**changes)
        monkeypatch.setattr(wb,'_continuous_cursor',interrupt)
    else:
        adopt=wb._adopt
        def interrupt(*args,**kwargs):
            result=adopt(*args,**kwargs)
            if args[0]==env.art(eid,'stress')['id'] and not stopped:
                stopped.append(True)
                raise RunWait()
            return result
        monkeypatch.setattr(wb,'_adopt',interrupt)
    paused=wb._advance_continuous(cid)
    assert stopped and paused['state']=='running'
    assert paused['cursor']['stressReports']==1
    wb=env.wb=Workbench(wb.store.root,wb.executors)
    done=wb._advance_continuous(cid)
    assert done['state']=='done',done['reason']
    assert done['cursor']['stressReports']==1
    assert len(env.art(eid,'stress')['versions'])==1
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM ai_decision WHERE continuous_id=? AND stage='stress' AND kind='adopt'",(cid,)).fetchone()[0]==1


def test_report_fields_validation_rejects_invalid_paths_and_subfields():
    from workbench.stressrouting import ruling_errors

    sample = dict(
        retelling='旧复述',
        scope='01–05',
        diagnosis='旧诊断',
        issues=[
            dict(id='I1', stage='05', severity='normal', evidence='原引文1', problem='原问题1', sceneIds=['场01']),
            dict(id='I2', stage='05', severity='blocking', evidence='原引文2', problem='原问题2', sceneIds=['场01']),
        ],
        options=[dict(issueId='I2', changesCore=False, proposal='原方案', repairScope='场01')],
        productionNotes=[dict(id='P01', sceneIds=['场01'], note='原提醒')],
        notes='',
    )
    for valid in (
        ['retelling', 'issues.I2'],
        ['retelling', 'issues.I2.problem'],
        ['options'],  # single option auto-resolved
        ['options.I2', 'options.I2.proposal'],
        ['productionNotes'],  # single note auto-resolved
        ['productionNotes.P01.note'],
    ):
        assert ruling_errors(dict(action='revise_report', reason='修正', reportFields=valid), sample) == []
    # Multi-item field without specific item ID must be rejected; multi-scene retelling requires retellingScenes.
    assert ruling_errors(dict(action='revise_report', reason='修正', reportFields=['issues']), sample)
    two_scenes = [dict(id='场01'), dict(id='场02')]
    assert ruling_errors(dict(action='revise_report', reason='修正', reportFields=['retelling']), sample, script_scenes=two_scenes)
    assert ruling_errors(dict(action='revise_report', reason='修正', reportFields=['retelling'], retellingScenes=['场01']), sample, script_scenes=two_scenes) == []
    for invalid in (
        [],
        ['synopsis'],
        ['retelling.summary'],
        ['issues.I99'],
        ['issues.I99.problem'],
        ['issues.I2.nonexistent'],
        ['issues.I2.id'],
        ['issues.I2.problem.extra'],
        ['options.I99.proposal'],
        ['productionNotes.P99.note'],
    ):
        assert ruling_errors(dict(action='revise_report', reason='修正', reportFields=invalid), sample)


@pytest.mark.parametrize('named_fields', [
    ['retelling', 'issues.I2'],
    ['retelling', 'issues.I2.problem'],
])
def test_report_item_and_subfield_scope_preserved_and_resumed(tmp_path, named_fields):
    env, eid, cid = prepare(tmp_path)
    wb = env.wb
    upstream = {a['stage']: a['adopted_version_id'] for a in wb.episode_view(eid)['artifacts'] if a['stage'] != 'stress'}
    # Create an initial report version with two issues (I1, I2) and a retelling to correct.
    first_report = dict(
        scope='01–05',
        retelling='巡店员检查门锁，但正文未交代主人关系。',
        diagnosis='钥匙来源',
        issues=[
            dict(id='I1', stage='05', severity='normal', evidence='巡店', problem='I1原问题', sceneIds=['场01']),
            dict(id='I2', stage='05', severity='blocking', evidence='巡店员检查门锁', problem='I2原问题', sceneIds=['场01']),
        ],
        options=[
            dict(issueId='I1', changesCore=False, proposal='I1原方案', repairScope='场01'),
            dict(issueId='I2', changesCore=False, proposal='I2原方案', repairScope='场01'),
        ],
        productionNotes=[dict(id='P01', sceneIds=['场01'], note='保留原提醒')],
        notes='保留原备注',
    )
    stress_art = env.art(eid, 'stress')
    report_vid = wb.save_manual(stress_art['id'], stress_art['adopted_version_id'], first_report, f'{eid}stress0')['versionId']
    # Step 1: Capture the exact basisHash by running once with an invalid reply so the receipt
    # matches a real interrupted/failed run on the same report version.
    reason_text = '对照 I1 的写法，仅修正复述中主人关系判断，以及 I2 的问题描述。'
    saved_reply = json.dumps(dict(action='revise_report', reason=reason_text, reportFields=named_fields), ensure_ascii=False)
    judged_versions = []
    diag_attempts = []
    retelling_calls = []

    def fail_then_resume(req):
        m = wb.run_manifest(req.run_id)['manifest']
        kind = m.get('judgmentKind')
        if kind == '采用决定' and m['stage'] == 'stress':
            mat = json.loads(sections(req.prompt)['judgment_materials'])
            judged_versions.append(mat['version'])
            if mat['version'] == report_vid:
                return discussion(req, dict(action='revise_report', reason=reason_text, reportFields=['issues.I99']))
            return discussion(req, dict(action='adopt', reason='勘误完成，报告准确'))
        if kind == '06复述勘误':
            retelling_calls.append(req.run_id)
            return discussion(req, dict(before='但正文未交代主人关系。', after='场01已交代主人关系。'))
        if kind == '06诊断勘误':
            mat = json.loads(sections(req.prompt)['judgment_materials'])
            diag_attempts.append(mat)
            # Only I2 should be sent, even though reason mentions I1.
            assert [r['id'] for r in mat['report']['issues']] == ['I2']
            if named_fields == ['retelling', 'issues.I2.problem'] and len(diag_attempts) == 1:
                # Attempt to also mutate an uncommissioned subfield (evidence); must be rejected.
                return discussion(req, dict(issues=[dict(id='I2', stage='05', severity='blocking',
                                                         evidence='越界篡改引文', problem='I2订正后问题', sceneIds=['场01'])]))
            return discussion(req, dict(issues=[dict(id='I2', stage='05', severity='blocking',
                                                     evidence='巡店员检查门锁', problem='I2订正后问题', sceneIds=['场01'])]))
        if kind == '故事审查处理决定':
            return discussion(req, [dict(issueId='I2', waive=True, reason='放行')])
        return directed(req, m['provider'])

    for executor in wb.executors.values():
        executor.script = [fail_then_resume] * 40
    with transaction(wb.db_path) as db:
        c = wb._continuous_record(cid)['cursor']
        c.update(stage='stress', phase='judgment', stressRouting=1, stressReports=1)
        db.execute("UPDATE continuous_run SET cursor=?, state='running' WHERE id=?", (dumps(c), cid))
    # Trigger the first failure to record the exact basisHash for report_vid.
    stopped = wb._advance_continuous(cid)
    assert stopped['state'] in ('waiting_external', 'failed')
    # Replace the stored failed attempt's reply with the expert's dotted-path reply and mark failed (exact E50 state).
    with transaction(wb.db_path) as db:
        c = wb._continuous_record(cid)['cursor']
        receipt = c['judgmentReceipts']['采用决定:' + report_vid]
        receipt['attempts'][-1]['reply'] = saved_reply
        receipt['attempts'][-1]['problems'] = ['请在 reportFields 点名本报告确需修订的实际字段']
        db.execute("UPDATE continuous_run SET cursor=?, state='failed', reason='局部判断校验多次未通过' WHERE id=?", (dumps(c), cid))

    # Step 2: Resume without any new '采用决定' request for report_vid!
    judged_versions.clear()
    before_reports = wb._continuous_record(cid)['cursor'].get('stressReports', 0)
    resumed = wb.resume_continuous(cid, 'resume')
    assert resumed['state'] == 'done', resumed['reason']
    # Zero new 采用决定 requests for report_vid (saved reply reused); only the new revised report gets judged.
    assert report_vid not in judged_versions
    assert len(judged_versions) == 1
    assert len(retelling_calls) == 1
    assert len(diag_attempts) == (2 if named_fields == ['retelling', 'issues.I2.problem'] else 1)
    assert resumed['cursor'].get('stressReports', 0) == before_reports
    versions = env.art(eid, 'stress')['versions']
    assert len(versions) == 2
    old_c, new_c = versions[0]['content'], versions[1]['content']
    assert new_c['retelling'] == '巡店员检查门锁，场01已交代主人关系。'
    assert new_c['issues'][0] == old_c['issues'][0]  # I1 untouched
    assert new_c['issues'][1]['problem'] == 'I2订正后问题'
    assert new_c['issues'][1]['evidence'] == old_c['issues'][1]['evidence']
    assert new_c['issues'][1]['severity'] == old_c['issues'][1]['severity']
    for untouched in ('scope', 'diagnosis', 'options', 'productionNotes', 'notes'):
        assert new_c[untouched] == old_c[untouched]
    assert upstream == {a['stage']: a['adopted_version_id'] for a in wb.episode_view(eid)['artifacts'] if a['stage'] != 'stress'}


def test_scoped_draft_drops_uncommissioned_empty_decision_notes_and_publish_cues_row():
    from workbench.publishreview import validate_fixes
    from workbench.service import _scoped_draft_changes

    # E50 07 intake fix: uncommissioned empty decisionNotes must be stripped before JSON parsing.
    manifest = dict(manuscriptScope={'assets': ['state-milo-scales-ribbon', 'prop-top-catch-salmon']})
    changes = [
        dict(targetId='a1', field='assets', value='[]'),
        dict(targetId='a1', field='productionNoteResponses', value='[]'),
        dict(targetId='a1', field='decisionNotes', value=''),
    ]
    scoped = _scoped_draft_changes(None, dict(stage='asset_design'), manifest, changes)
    assert [c['field'] for c in scoped] == ['assets']

    # Stage 10 duplicate quote in cues requires explicit row number at ruling time.
    pub = dict(cues=[dict(at='00:05', action='低音渐入'), dict(at='00:25', action='低音渐入')])
    dup_fix = dict(action='revise', reason='改第二条', fixes=[dict(field='cues', quote='低音渐入', instruction='改为鼓点切入')])
    assert validate_fixes(dup_fix, pub)
    dup_fix['fixes'][0]['row'] = 2
    assert validate_fixes(dup_fix, pub) == []
