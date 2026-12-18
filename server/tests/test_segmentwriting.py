import json

import pytest

from test_continuous_finishing import finishing_fixture
from workbench.executors.fake import draft, official_segment_text, sections
from workbench.executors.base import ExecOutcome


def segment_text(req, action):
    shots = json.loads(sections(req.prompt)["plan_layout"])["shots"]
    return official_segment_text(shots, action)


def test_repeated_storyboard_times_reach_writer_without_stopping(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path,through_plan=True)
    plan = case['plan']
    note = '首帧（第2—3秒）看见金光，首秒（全片第2—3秒）下摇露出水槽'
    plan['shots'][0]['action'] = note
    env.save_adopt(case['eid'],'plan',plan,'annotated-shot')
    job = env.wb.create_task(case['eid'],'prompts','按段整理',prompt_images=False,
                             executor={'create':{'provider':'codex'}})
    seen = []
    def write(req):
        packet = sections(req.prompt)
        sid, = json.loads(packet['prompt_scaffold'])
        seen.append(sid)
        if sid == 'G01':
            assert json.loads(packet['plan_layout'])['shots'][0]['action'] == note
            assert json.loads(packet['prompt_scaffold'])[sid]['refs']
            assert '不在正文内另起时间线' in req.prompt
        return draft(req, segments=json.dumps({sid:dict(txt=segment_text(req, "The camera tilts down to the trough."),sound={})}))
    env.codex.script = [write,write]
    env.drain(job['runId'])
    assert seen == ['G01','G02']
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(job['runId'],)).fetchone()[0] == 'succeeded'


def test_retry_starts_at_unfinished_segment(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path,through_plan=True)
    wb = env.wb
    job = wb.create_task(case["eid"], "prompts", "逐段起草",  prompt_images=False,
                         executor={"create":{"provider":"codex"}})
    seen = []
    def write(req):
        packet = sections(req.prompt)
        sid, = json.loads(packet["prompt_scaffold"])
        seen.append(sid)
        assert {s["segment"] for s in json.loads(packet["plan_layout"])["shots"]} == {sid}
        return draft(req, segments=json.dumps([{"id":sid, "txt":segment_text(req, "The dog steps forward."), "sound":{}}]))
    env.codex.script = [write, lambda req: ExecOutcome(False,error_class="timeout")]
    env.drain(job["runId"])
    with env.db() as db:
        rows = db.execute("SELECT segment FROM prompt_segment_result").fetchall()
        assert [r[0] for r in rows] == ["G01"]
    retry = wb.retry_run(job["runId"])
    env.codex.script = [write]
    env.drain(retry["runId"])
    assert seen == ["G01","G02"]
    with env.db() as db:
        run = db.execute("SELECT status,diagnostic FROM run WHERE id=?", (retry["runId"],)).fetchone()
        assert run["status"] == "succeeded", run["diagnostic"]


def test_resume_synchronizes_background_cast_without_discarding_the_first_segment(tmp_path, monkeypatch):
    from workbench.stressrepairs import adopted

    env, case, cid, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    roles = wb._continuous_version(env.art(eid, "characters")["adopted_version_id"])
    role = dict(id="cafe-patrons", name="咖啡馆路人", identity="只露手臂", goal="按住杯子",
                behavior="抓住餐巾", identityRequired=False, identityReason="背景手臂")
    env.save_adopt(eid, "characters", dict(roles, characters=[*roles["characters"], role]), "add-patron")
    board = case["plan"]
    for shot in board["shots"]:
        shot.update(visibleRoles=["cafe-patrons"] if shot["segment"] == "G02" else [], propStates={})
    env.save_adopt(eid, "plan", board, "patron-board")
    wb.set_cast(eid, "G02", "cafe-patrons", "absent", note="旧出镜登记")

    def legacy_matrix(_):
        matrix = current_matrix(eid)
        row = next(r for r in matrix["rows"] if r["segment"] == "G02")
        row["cells"]["cafe-patrons"] = dict(status="absent", assetVersionId=None, cells=[], note="旧出镜登记")
        return matrix

    current_matrix = wb.cast_matrix
    with monkeypatch.context() as frozen:
        frozen.setattr(wb, "cast_matrix", legacy_matrix)
        job = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False)

    written = []

    def write(req):
        packet = sections(req.prompt)
        sid, = json.loads(packet["prompt_scaffold"])
        written.append(sid)
        if sid == "G02":
            cell = json.loads(packet["cast_bindings"])["rows"][0]["cells"]["cafe-patrons"]
            assert cell["status"] == "ok" and cell["assetVersionId"] is None
        return draft(req, segments=json.dumps({sid: {"txt": segment_text(req, "The camera holds on the cup.")}}))

    def stop(req):
        wb.stop_run(req.run_id)
        return ExecOutcome(False, error_class="cancelled")

    original = job["runId"]
    env.codex.script = [write, stop]
    env.drain(original)
    with env.db() as db:
        first = db.execute("SELECT fields FROM prompt_segment_result WHERE task_id=? AND segment='G01'",
                           (job["taskId"],)).fetchone()[0]
        base = adopted(db, eid)
        stamp = wb._continuous_user_stamp(db, eid, [original])
    wb._continuous_cursor(cid, queue=[original], ownedRuns=[original], runId=original, phase="draft",
                          base=base, userStamp=stamp, pendingUserChange=False)
    wb._continuous_update(cid, state="paused", pause_requested=1)

    def advance(cid):
        wb._continuous_execute(cid)
        return wb._continuous_record(cid)

    monkeypatch.setattr(wb, "_advance_continuous", advance)
    env.codex.script = [write]
    wb.resume_continuous(cid, command_id="resume-old-board")
    assert written == ["G01", "G02"]
    result = env.art(eid, "prompts")["versions"][-1]["content"]["segments"]
    assert result["G01"]["txt"] == json.loads(first)["segments"]["G01"]["txt"]
    with env.db() as db:
        assert db.execute("SELECT status FROM cast_cell WHERE episode_id=? AND role='cafe-patrons'", (eid,)).fetchone()[0] == "absent"
    assert wb.cast_matrix(eid)["rows"][1]["cells"]["cafe-patrons"]["status"] == "ok"


@pytest.mark.parametrize("fixed_input", [True, False])
def test_continuous_prompt_validation_does_not_repeat_indefinitely(tmp_path, monkeypatch, fixed_input):
    from workbench.continuous import Halt

    env, case, cid, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    original_check = wb._prompt_reference_errors
    sent = []

    def check(db, eid, entries, **kwargs):
        if fixed_input and "G02" in entries and "txt" not in entries["G02"]:
            return ["G02 的绑定需要修正"]
        return original_check(db, eid, entries, **kwargs)

    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        sent.append(sid)
        text = "正文含中文描述" if sid == "G02" and not fixed_input else segment_text(req, "The dog steps forward.")
        return draft(req, segments=json.dumps({sid: {"txt": text}}))

    monkeypatch.setattr(wb, "_prompt_reference_errors", check)
    job = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False)
    env.codex.script = [write] * 5
    with pytest.raises(Halt):
        wb._continuous_execute(cid, job["runId"])
    record = wb._continuous_record(cid)
    assert record["state"] == "failed"
    assert sent == (["G01"] if fixed_input else ["G01", "G02", "G02"])
    assert wb.continuous_view(eid)["execution"]["segmentProgress"]["done"] == 1
    if fixed_input:
        assert "09 输入校验未通过" in record["reason"]
        monkeypatch.setattr(wb, "_prompt_reference_errors", original_check)
        monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
        env.codex.script = [write]
        wb.resume_continuous(cid)
        assert sent == ["G01", "G02"]
    else:
        assert "09 原段补正后仍未通过" in record["reason"]


def test_stopped_prompt_request_offers_explicit_resume_from_saved_segments(tmp_path, monkeypatch):
    from workbench.continuous import Halt
    from workbench.errors import Conflict

    env, case, cid, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    job = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False, executor={"create": {"provider": "codex"}})
    original = job["runId"]
    written = []

    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        written.append(sid)
        return draft(req, segments=json.dumps({sid: {"txt": segment_text(req, "The dog steps forward.")}}))

    def stopped(req):
        assert list(json.loads(sections(req.prompt)["prompt_scaffold"])) == ["G02"]
        (req.workdir / "api-dispatch-1.json").write_text(json.dumps(
            dict(state="submitted", provider="api:compatible", clientRequestId="original", status=200)
        ))
        wb.stop_run(req.run_id)
        return ExecOutcome(False, error_class="submission_unknown")

    env.codex.script = [write, stopped]
    env.drain(original)
    marker, = wb.store.run_dir(original).rglob("api-dispatch-*.json")
    receipt = marker.read_bytes()
    wb._continuous_cursor(cid, phase="draft")
    with pytest.raises(Halt):
        wb._continuous_execute(cid, original)
    assert wb._continuous_record(cid)["state"] == "failed"
    execution = wb.continuous_view(eid)["execution"]
    assert execution["canResubmitUnknown"]
    assert execution["segmentProgress"] == dict(unit="segment", done=1, total=2, current="G02")
    task, = env.art(eid, "prompts")["tasks"]
    assert task["runs"][0]["canResubmitUnknown"] and not task["runs"][0]["canRetry"]
    with pytest.raises(Conflict):
        wb.retry_run(original)

    retry = wb.retry_run(original, resubmit_unknown=True, command_id="resume-remaining")["runId"]
    env.codex.script = [write]
    env.drain(retry)
    assert written == ["G01", "G02"]
    assert marker.read_bytes() == receipt
    manifest = wb.run_manifest(retry)["manifest"]
    assert manifest["unknownResubmission"]["sourceRunId"] == original
    assert manifest["unknownResubmission"]["clientRequestIds"] == ["original"]
    assert list(env.art(eid, "prompts")["versions"][-1]["content"]["segments"]) == ["G01", "G02"]
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_record)
    resumed = wb.resume_continuous(cid, command_id="continue-episode")
    assert resumed["cursor"]["runId"] == retry
    assert retry in resumed["cursor"]["ownedRuns"]


def test_merge_same_reminder_across_segments():
    from workbench.segmentwriting import combined_fields
    item = dict(id="P08", reportVersionId="report", owner="prompts", status="applied")
    result = combined_fields([dict(productionNoteResponses=[dict(item,whereIds=[sid],reason=sid)])
                              for sid in ("seg-01","seg-02")])
    merged, = result["productionNoteResponses"]
    assert merged["whereIds"] == ["seg-01","seg-02"]
    assert merged["reason"].splitlines() == merged["whereIds"]


def test_decision_quotes_are_checked_and_repaired_per_segment(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path,through_plan=True)
    wb, eid = env.wb, case["eid"]
    code = wb.add_decision(eid,"描写狗的动作","prompts","episode",[],"dog-action")["code"]
    job = wb.create_task(eid,"prompts","逐段落实要求",prompt_images=False,
                         executor={"create":{"provider":"codex"}})
    seen = []
    lines = {"G01":"The dog steps forward.", "G02":"The dog steps back."}

    def writer(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        seen.append(sid)
        quote = lines["G01"] if len(seen) < 4 else lines[sid]
        note = dict(decision=code,status="applied",where=sid,quote=quote)
        return draft(req,segments=json.dumps({sid:dict(txt=segment_text(req, lines[sid]),sound={})}),
                     decisionNotes=json.dumps([note]))

    env.codex.script = [writer]*2
    env.drain(job["runId"])
    assert seen == ["G01","G02"]
    with env.db() as db:
        run = db.execute("SELECT status,diagnostic,format_attempts FROM run WHERE id=?",(job["runId"],)).fetchone()
        assert run["status"] == "succeeded", run["diagnostic"]
        assert run["format_attempts"] == 0
        assert sorted(r[0] for r in db.execute("SELECT segment FROM prompt_segment_result")) == ["G01","G02"]
    version, = env.art(eid,"prompts")["versions"]
    notes = version["content"]["decisionNotes"]
    assert [(n["decision"],n["segmentId"],n["quote"]) for n in notes] == [(code,"G01",lines["G01"])]
    assert all(txt in version["content"]["segments"][sid]["txt"] for sid,txt in lines.items())
    assert not wb.adoption_gate(version["id"])["formatErrors"]


def test_local_revision_keeps_other_decision_quotes():
    from workbench.decisions import revised_segment_notes, check_decision_notes
    old = [dict(decision="D01",segmentId=sid,status="applied",where=sid,quote="Old.")
           for sid in ("G01","G02")]
    change = dict(decision="D01",status="applied",where="G02",quote="New.")
    updated = revised_segment_notes(old,[change],{"G02"},{"G01","G02"})
    assert updated == [old[0],dict(change,segmentId="G02")]
    content = dict(segments={"G01":{"txt":"Old."},"G02":{"txt":"New."}},decisionNotes=updated)
    check = lambda: check_decision_notes([{"code":"D01"}],"prompts",content,{})
    assert check() == []
    updated.append(updated[-1])
    assert check() == ["G02：决定 D01 的落点重复"]


def test_writer_repairs_only_failed_segment_with_previous_reply(tmp_path):
    env, case, cid, _ = finishing_fixture(tmp_path,through_plan=True)
    wb, eid = env.wb, case['eid']
    wb.save_episode_expert(eid,'antigravity','chosen-expert')
    job = wb.create_task(eid,'prompts','按段写',prompt_images=False,
                         executor={'create':{'provider':'codex'}})
    wb._continuous_cursor(cid,stage='prompts')
    before=(len(env.codex.calls),len(env.ag.calls))
    def good(req):
        sid, = json.loads(sections(req.prompt)['prompt_scaffold'])
        return draft(req,segments=json.dumps({sid:{'txt':segment_text(req, "The dog steps forward."),'sound':{}}}))
    def broken(req):
        return draft(req,segments=json.dumps({'WRONG':{'txt':'A red umbrella.','sound':{}}}))
    def different_error(req):
        assert req.model!='chosen-expert' and 'A red umbrella.' in req.prompt
        return draft(req,segments=json.dumps({'G02':{'txt':'','sound':{}}}))
    from workbench.continuous import Halt
    env.codex.script=[good,broken,different_error]
    with pytest.raises(Halt):
        wb._continuous_execute(cid,job['runId'])
    receipt = json.loads((wb.store.run_dir(job['runId'])/'segment-repair.json').read_text())
    assert receipt['segment'] == 'G02' and receipt['initialError'] != receipt['error']
    assert wb._continuous_record(cid)['state']=='failed'
    assert wb.restart_continuous_runs() == []
    assert len(env.codex.calls)-before[0] == 3
    assert len(env.ag.calls) == before[1]
    assert not env.art(eid,'prompts')['versions']



def test_notes_only_revision_preserves_prompt_and_sibling_notes(tmp_path):
    import pytest
    from workbench.errors import Rejected
    env, case, cid, _ = finishing_fixture(tmp_path,through_plan=True)
    wb, eid = env.wb, case['eid']
    writer = {'create':{'provider':'codex'}}
    initial = wb.create_task(eid,'prompts','写两段',prompt_images=False,executor=writer)
    def first(req):
        sid, = json.loads(sections(req.prompt)['prompt_scaffold'])
        return draft(req,segments=json.dumps({sid:{'txt':segment_text(req, "The dog pauses."),'sound':{}}}),
                     notes=sid+' 服装见图6')
    env.codex.script=[first,first]
    env.drain(initial['runId'])
    base=env.art(eid,'prompts')['versions'][-1]
    job=wb.create_task(eid,'prompts','只修第一段图号',base_version_id=base['id'],prompt_segments=['G01'],
                       prompt_notes_only=True,prompt_images=False,executor=writer)
    def correct(req):
        packet=sections(req.prompt)
        assert list(json.loads(packet['prompt_scaffold']))==['G01']
        assert 'G02' not in packet['base_version']
        return draft(req, notes='G01 服装见图5', segments='不是段正文格式', productionNoteResponses='不是登记格式')
    env.codex.script=[correct]
    env.drain(job['runId'])
    revised=env.art(eid,'prompts')['versions'][-1]
    assert revised['content']==dict(base['content'],notes='G01 服装见图5\nG02 服装见图6')
    with pytest.raises(Rejected,match='逐段核对'):
        wb.submit_review(revised['id'],'accidental-whole-review')

    # Simulate an old system merge that undid exactly the notes field (E23).
    from workbench.db import transaction
    with transaction(wb.db_path) as db:
        stale=wb._new_version(db,job['artifactId'],revised['id'],'manual',dict(revised['content'],notes=base['content']['notes']))
        db.execute("INSERT INTO review VALUES('legacy',?,?,?,1,'prompts','revise','session','reader','[]',0,'',NULL)",
                   (stale,initial['runId'],'snapshot'))
        loc=json.dumps(dict(anchor='notes 中第一段',objectId='G01'))
        db.execute("INSERT INTO issue VALUES('note','legacy',1,?,'reference',NULL,NULL,'revise','备注图号',1)",(loc,))
        cursor=json.loads(db.execute('SELECT cursor FROM continuous_run WHERE id=?',(cid,)).fetchone()[0])
        cursor.update(stage='prompts',promptCandidate=stale,ownedVersions=[stale],ownedRuns=[job['runId']],pendingUserChange=False)
        db.execute("UPDATE continuous_run SET state='failed',cursor=? WHERE id=?",(json.dumps(cursor),cid))
        cursor['userStamp']=wb._continuous_user_stamp(db,eid,cursor['ownedRuns'])
        db.execute("UPDATE continuous_run SET cursor=? WHERE id=?",(json.dumps(cursor),cid))
    assert wb.restart_continuous_runs()==[cid]
    assert wb._continuous_record(cid)['cursor']['promptCandidate']==revised['id']
    assert wb._resume_prompt_candidate(cid,revised['id'])==revised['id']
    assert wb.restart_continuous_runs()==[]


def test_legacy_unlabelled_notes_use_an_exact_replacement(tmp_path):
    env,case,_,vid=finishing_fixture(tmp_path)
    wb=env.wb
    art=env.art(case['eid'],'prompts')
    base=wb.save_manual(art['id'],vid,{'notes':'开场杯子见图6。第二段保留木门。'},'old-note')['versionId']
    job=wb.create_task(case['eid'],'prompts','开场杯子应用图5',base_version_id=base,prompt_segments=['G01'],
                       prompt_notes_only=True,prompt_images=False,executor={'create':{'provider':'codex'}})
    env.codex.script=[lambda req:draft(req,notes=json.dumps({'before':'开场杯子见图6','after':'开场杯子见图5'}))]
    env.drain(job['runId'])
    revised=env.art(case['eid'],'prompts')['versions'][-1]
    assert revised['content']==dict(wb._continuous_version(base),notes='开场杯子见图5。第二段保留木门。')


def test_unscoped_prompt_revision_selects_and_resumes_only_one_segment(tmp_path):
    env, case, _, _ = finishing_fixture(tmp_path,through_plan=True)
    wb, eid = env.wb, case['eid']
    initial = wb.create_task(eid, 'prompts', '写两段',  prompt_images=False)
    def create(req):
        sid, = json.loads(sections(req.prompt)['prompt_scaffold'])
        return draft(req, segments=json.dumps({sid: {'txt': segment_text(req, f"The dog pauses at {sid}.")}}))
    env.codex.script = [create, create]
    env.drain(initial['runId'])
    base = env.art(eid, 'prompts')['versions'][-1]
    job = wb.create_task(eid, 'prompts', '修改最后一个动作', base_version_id=base['id'], prompt_images=False)
    def locate(req):
        packet = sections(req.prompt)
        assert set(json.loads(packet['segment_index'])) == {'G01', 'G02'}
        assert not req.images and 'The dog pauses' not in req.prompt
        return draft(req, segments='["G02"]', notes='越界备注', decisionNotes='不是登记格式')
    env.codex.script = [locate, lambda req: ExecOutcome(False, error_class='timeout')]
    env.drain(job['runId'])
    retry = wb.retry_run(job['runId'])
    def amend(req):
        packet = sections(req.prompt)
        assert set(json.loads(packet['base_version'])['segments']) == {'G02'}
        assert set(json.loads(packet['prompt_scaffold'])) == {'G02'}
        return draft(req, segments=json.dumps({'G02': {'txt':segment_text(req, "The dog turns around.")}}))
    env.codex.script = [amend]
    env.drain(retry['runId'])
    revised = env.art(eid, 'prompts')['versions'][-1]
    assert revised['content']['segments']['G01'] == base['content']['segments']['G01']
    assert revised['content'].get('notes') == base['content'].get('notes')
    assert 'The dog turns around.' in revised['content']['segments']['G02']['txt']


@pytest.mark.parametrize('document_mode', [False, True])
def test_top_level_notes_keeps_edit_and_discards_body(tmp_path, document_mode):
    env, case, _, vid = finishing_fixture(tmp_path)
    wb = env.wb
    original = wb._continuous_version(vid)
    env.codex.strict_schema = not document_mode
    job = wb.create_task(case['eid'], 'prompts', '修正管理备注', base_version_id=vid, prompt_notes_only=True)
    def mixed_reply(req):
        p = sections(req.prompt)
        assert set(json.loads(p['base_version'])) == {'notes'}
        assert not req.images and 'prompt_scaffold' not in p and 'segment_index' not in p
        if document_mode:
            return dict(segments={'G02': {'txt': 'overwrite'}}, notes='新备注', productionNoteResponses='')
        return draft(req, segments='{"G02":{"txt":"overwrite"}}', notes='新备注', productionNoteResponses='')
    calls = len(env.codex.calls)
    env.codex.script = [mixed_reply]
    env.drain(job['runId'])
    saved = env.art(case['eid'], 'prompts')['versions'][-1]
    assert saved['content'] == dict(original, notes='新备注')
    assert len(env.codex.calls) == calls + 1

    unchanged = wb.create_task(case['eid'], 'prompts', '修正管理备注', base_version_id=saved['id'], prompt_notes_only=True)
    env.codex.script = [mixed_reply, mixed_reply]
    env.drain(unchanged['runId'])
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?', (unchanged['runId'],)).fetchone()[0] == 'failed'
    assert env.art(case['eid'], 'prompts')['versions'][-1]['id'] == saved['id']


def test_top_notes_correction_never_requests_segment_output(tmp_path):
    env, case, _, vid = finishing_fixture(tmp_path)
    wb = env.wb
    sent = []
    def reply(req):
        sent.append(req.prompt)
        return draft(req, notes="第一段已核对。" if len(sent) > 1 else "")
    env.codex.script = [reply, reply]
    job = wb.create_task(case["eid"], "prompts", "只改全片备注", base_version_id=vid, prompt_notes_only=True)
    env.drain(job["runId"])
    saved = env.art(case["eid"], "prompts")["versions"][-1]
    assert saved["content"] == dict(wb._continuous_version(vid), notes="第一段已核对。")
    assert len(sent) == 2
    for text in sent:
        assert "可写字段：notes\n" in text and "只提交顶层 notes" in text
        assert "只提交受影响的 segments" not in text and "notes 或局部补丁" not in text


def test_locator_can_keep_all_segments(tmp_path, monkeypatch):
    env, case, cid, vid = finishing_fixture(tmp_path)
    wb = env.wb
    def locate(cid, kind, vid, instruction, material, validate, **kw):
        assert validate({'segments':[]}) == [] and validate({'segments':['不存在']})
        assert set(material['segments']) == {'G01', 'G02'}
        return {'segments':[]}, None
    monkeypatch.setattr(wb, '_continuous_bounded_json', locate)
    assert wb._prompt_problem_segments(cid, vid, '没有具体内容问题') == set()
    assert wb._prompt_problem_segments(cid, vid, 'G01：回复不是可解析的 JSON：Expecting value') == set()
    assert wb._prompt_problem_segments(cid, vid, 'G01 回包 JSON 格式错误') == set()
    assert wb._prompt_problem_segments(cid, vid, "G01：Expecting ',' delimiter: line 4") == set()
    assert wb._prompt_problem_segments(cid, vid, 'G02 镜头方向写反') == {'G02'}


def test_e36_four_a_receipt_requires_third_shot_before_h3_reads_it(tmp_path):
    from helpers import Env
    from test_continuous_wake import run_record
    from workbench.h3rework import shot_window_mapping
    from workbench.officialh3 import package_text

    env = Env(tmp_path)
    case = env.full_episode(segments={'SEG04a':[2000,2000,2000]},through_plan=True,deliver=False)
    wb,eid=env.wb,case['eid']
    cid=run_record(env,eid,stage='prompts')
    job=wb.create_task(eid,'prompts','本段提示词',prompt_images=False,executor={'create':{'provider':'codex'}})
    calls=[]
    def respond(req):
        packet=sections(req.prompt)
        assert list(json.loads(packet['prompt_scaffold']))==['SEG04a']
        windows=json.loads(packet['plan_layout'])['shots']
        txt=official_segment_text(windows, 'The dog follows the bird.')
        if not calls:
            txt=txt.replace('[Shot 3]','')
        calls.append(req.run_id)
        return draft(req,segments=json.dumps({'SEG04a':dict(txt=txt,sound={})}))
    env.codex.script=[respond,respond]
    wb._continuous_execute(cid,job['runId'])
    versions=env.art(eid,'prompts')['versions']
    assert len(versions)==1 and len(calls)==2
    txt=package_text(versions[0]['content']['segments']['SEG04a']['txt'])
    assert shot_window_mapping(txt,case['plan']['shots'])=={1:1,2:2,3:3}
    wb._continuous_execute(cid,job['runId'])
    assert len(calls)==2 and len(env.art(eid,'prompts')['versions'])==1


@pytest.mark.parametrize("change", ["registration", "legacy-registration", "second-image", "first-decision"])
def test_retry_compares_actual_segment_inputs_before_reusing_completed_bodies(tmp_path, monkeypatch, change):
    """A failed assembly must not discard successful segments, even if the manifest changed."""
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    original = case["img"]["versionId"]
    plan = case["plan"]
    plan["shots"][0]["origin"]["scene"] = "场01"
    for shot in plan["shots"]:
        shot["startAssetId"] = original
    env.save_adopt(eid, "plan", plan, "frozen-sources")
    seen = []
    def write(req):
        packet = sections(req.prompt)
        sid, = json.loads(packet["prompt_scaffold"])
        seen.append(sid)
        if change == "first-decision" and len(seen) > 2:
            assert sid == "G01" and "本场看门锁" in packet["director_decisions"]
        return draft(req, segments=json.dumps({sid:dict(txt=segment_text(req, "The dog checks the lock."))}))
    job = wb.create_task(eid, "prompts", "按分镜组装", prompt_images=False)
    env.codex.script = [write] * 4
    check = wb._precheck
    def interrupt(run, task, kind, result):
        errors = check(run, task, kind, result)
        assert not errors, errors
        return ["模拟两段已保存后，本地整稿组装中断"]
    with monkeypatch.context() as patch:
        patch.setattr(wb, "_precheck", interrupt)
        env.drain(job["runId"])
    assert seen == ["G01", "G02"]
    assert not env.art(eid, "prompts")["versions"]
    replacement = original
    if change == "legacy-registration":
        with env.db() as db:
            for row in db.execute("SELECT rowid,fields FROM prompt_segment_result WHERE task_id=?", (job["taskId"],)):
                legacy = {k:v for k,v in json.loads(row["fields"]).items() if k != "_segmentInput"}
                db.execute("UPDATE prompt_segment_result SET fields=? WHERE rowid=?", (json.dumps(legacy),row["rowid"]))
    if change == "second-image":
        replacement = env.image(case["pid"],eid,"门口", "scene",rgb=(110,120,130))["versionId"]
        plan["shots"][-1]["startAssetId"] = replacement
    elif change == "first-decision":
        wb.add_decision(eid, "本场看门锁", "prompts", "scenes", ["场01"], "scene-one")
    else:
        plan["decisionNotes"] = [dict(decision="历史编号",status="applied",where="S01",quote="不存在")]
    env.save_adopt(eid, "plan", plan, "refresh-plan")
    retry = wb.retry_run(job["runId"])
    env.drain(retry["runId"])
    assert seen == ["G01", "G02"] + {"registration":[], "legacy-registration":[], "second-image":["G02"], "first-decision":["G01"]}[change]
    version, = env.art(eid,"prompts")["versions"]
    result = version["content"]["segments"]
    assert result["G01"]["refs"][0]["assetVersionId"] == original
    assert result["G02"]["refs"][0]["assetVersionId"] == replacement
    assert not wb.adoption_gate(version["id"])["formatErrors"]
    assert "_segmentInput" not in version["content"]


@pytest.mark.parametrize("updated", [False,True])
def test_manual_retry_recovers_old_quote_only_rejection_without_new_request(tmp_path, updated):
    from workbench.storage import canonical
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    wb.add_decision(eid, "表现狗的动作", "prompts", "episode", [], "dog")
    case["plan"]["shots"][-1]["origin"]["scene"] = "场01"
    env.save_adopt(eid,"plan",case["plan"],"new-first-scene")
    job = wb.create_task(eid,"prompts","逐段组装",prompt_images=False)
    saved = []
    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        entry = dict(txt=segment_text(req,"The dog steps back."))
        if sid == "G02":
            saved.append(draft(req,segments=json.dumps({sid:entry}),decisionNotes="旧登记损坏"))
            return draft(req,segments="{}")
        return draft(req,segments=json.dumps({sid:entry}))
    env.codex.script = [write] * 3
    env.drain(job["runId"])
    receipt = wb.store.run_dir(job["runId"])/"segment-repair.json"
    data = json.loads(receipt.read_bytes())
    assert data["segment"] == "G02"
    receipt.write_bytes(canonical(dict(data, previousResponse=saved[-1],error="决定 D01 的引文不在本稿中")))
    original = receipt.read_bytes()
    before = len(env.codex.calls)
    if updated:
        wb.add_decision(eid,"本场望向门锁","prompts","scenes",["场01"],"new-rule")
        def fresh(req):
            packet = sections(req.prompt)
            assert list(json.loads(packet["prompt_scaffold"])) == ["G02"]
            assert "本场望向门锁" in packet["director_decisions"]
            return draft(req,segments=json.dumps({"G02":dict(txt=segment_text(req,"The dog watches the lock."))}))
        env.codex.script = [fresh]
    retry = wb.retry_run(job["runId"])
    assert (retry["runId"] != job["runId"]) == updated
    env.drain(retry["runId"])
    assert len(env.codex.calls) == before + int(updated) and receipt.read_bytes() == original
    version, = env.art(eid,"prompts")["versions"]
    assert set(version["content"]["segments"]) == {"G01", "G02"}
    assert not version["content"].get("decisionNotes")
    assert not wb.adoption_gate(version["id"])["formatErrors"]


def test_wrong_second_image_is_blocked_before_writing_and_retry_reuses_first(tmp_path, monkeypatch):
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case["eid"]
    actual_inputs = wb._extra_creation_inputs
    def wrong_image(db, task):
        entries = actual_inputs(db,task)
        frozen, = [e for e in entries if e["role"] == "prompt_scaffold"]
        segments = json.loads(frozen["text"])
        segments["G02"]["refs"][0]["assetVersionId"] = "other-episode-image"
        frozen["text"] = json.dumps(segments)
        return entries
    with monkeypatch.context() as patch:
        patch.setattr(wb, "_extra_creation_inputs", wrong_image)
        job = wb.create_task(eid, "prompts", "核对实际图片", prompt_images=False)
    seen = []
    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        seen.append(sid)
        return draft(req,segments=json.dumps({sid:dict(txt=segment_text(req,"The dog watches the door."))}))
    env.codex.script = [write] * 3
    env.drain(job["runId"])
    assert seen == ["G01"]
    with env.db() as db:
        run = db.execute("SELECT reason,diagnostic FROM run WHERE id=?", (job["runId"],)).fetchone()
        assert run["reason"] == "分段提示词输入校验失败" and "G02" in run["diagnostic"]
    retry = wb.retry_run(job["runId"])
    env.drain(retry["runId"])
    assert seen == ["G01","G02"]
    version, = env.art(eid,"prompts")["versions"]
    assert version["content"]["segments"]["G02"]["refs"][0]["assetVersionId"] == case["img"]["versionId"]
    assert not wb.adoption_gate(version["id"])["formatErrors"]


@pytest.mark.parametrize(('resume', 'prompt_images'), [(False, False), (True, False), (True, True)])
def test_missing_segment_map_brace_reuses_fourth_segment(tmp_path, monkeypatch, resume, prompt_images):
    from helpers import Env
    from test_saved_reply_resume import resume_queue
    env = Env(tmp_path)
    ids = [f'G{i:02}' for i in range(1, 9)]
    case = env.full_episode(segments={sid:[8000] for sid in ids}, through_plan=True, deliver=False)
    wb, eid = env.wb, case['eid']
    env.codex.strict_schema = False
    job = wb.create_task(eid, 'prompts', '逐段起草', prompt_images=prompt_images)
    calls = []
    raw = []
    def write(req):
        sid, = json.loads(sections(req.prompt)['prompt_scaffold'])
        assert [image.stem for image in req.images] == ([case['img']['versionId']] if prompt_images else [])
        calls.append(sid)
        entry = dict(txt=segment_text(req, 'The dog steps forward.'), sound={})
        doc = dict(segments={sid:entry}, notes=['镜头备注'], supplements=[])
        if sid == ids[3]:
            body = json.dumps(doc, ensure_ascii=False).replace('}, "notes":', ', "notes":', 1)
            raw.append(body)
            if not resume:
                (req.workdir.parent / f'raw-response-{req.attempt}.txt').write_text(body)
            return ExecOutcome(False, error_class='schema', diagnostic='invalid JSON')
        return doc
    env.codex.script = [write] * 10
    env.drain(job['runId'])
    if resume:
        # Model the persisted pre-fix receipt, without running a second copy of the writer.
        path = wb.store.run_dir(job['runId']) / 'segment-repair.json'
        receipt = dict(json.loads(path.read_text()), previousResponse=raw[-1])
        path.write_text(json.dumps(receipt))
        with env.db() as db:
            first = dict(db.execute('SELECT segment,fields FROM prompt_segment_result WHERE task_id=?',(job['taskId'],)))
        assert list(sorted(first)) == ids[:3]
        calls.clear()
        content = resume_queue(env, eid, job['runId'], 'prompts', monkeypatch)
        assert calls == ids[4:]
        assert json.loads(path.read_text()) == receipt
        with env.db() as db:
            after = dict(db.execute('SELECT segment,fields FROM prompt_segment_result WHERE task_id=?',(job['taskId'],)))
        assert all(after[sid] == fields for sid, fields in first.items())
    else:
        assert calls == ids
        content = env.art(eid,'prompts')['versions'][-1]['content']
    assert set(content['segments']) == set(ids)
    assert content['segments'][ids[3]]['txt'] == json.loads(raw[-1]+'}')['segments'][ids[3]]['txt']


@pytest.mark.parametrize('raw', [
    '{"segments":{"G03":{"txt":"wrong segment"},"notes":[]}',
    '{"segments":{"G04":{"txt":"incomplete',
    '{"segments":{"G04":{"txt":"a","txt":"b"},"notes":[]}',
    '{"segments":{"G04":{"txt":"a"},"G05":{"txt":"b"},"notes":[]}',
    '{"segments":{"G04":{"txt":"a"},"notes":[],"segments":{}}',
    '{"segments":{"G04":{"txt":"a"},"notes":[],"unexpected":"x"}',
    '{"segments":{"G04":{"txt":"a"},"notes":[]} trailing',
])
def test_missing_brace_requires_a_unique_complete_segment_and_metadata(raw):
    from workbench.segmentwriting import repair_segment_document
    assert repair_segment_document(raw, 'G04') is None


def test_retry_after_image_replacement_sends_current_image_only_to_capable_writer(tmp_path):
    from workbench.errors import ExecutorUnavailable

    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb, eid = env.wb, case['eid']
    old = case['img']['versionId']
    for shot in case['plan']['shots']:
        if shot['segment'] == 'G01':
            shot['startAssetId'] = old
    env.save_adopt(eid, 'plan', case['plan'], 'bind-first-segment')
    job = wb.create_task(eid, 'prompts', '逐段组装', prompt_images=True)
    sent = []
    saved = []

    def writer(req):
        sid, = json.loads(sections(req.prompt)['prompt_scaffold'])
        image, = req.images
        sent.append((sid, image.stem))
        body = draft(req, segments=json.dumps({sid:dict(txt=segment_text(req, 'The dog waits.'))}))
        if sid == 'G02' and image.stem == old:
            saved.append(body)
            return draft(req, segments='{}')
        return body

    env.codex.script = [writer] * 3
    env.drain(job['runId'])
    assert sent == [('G01', old), ('G02', old), ('G02', old)]
    receipt = wb.store.run_dir(job['runId']) / 'segment-repair.json'
    original = json.dumps(dict(json.loads(receipt.read_bytes()), previousResponse=saved[-1]))
    receipt.write_text(original)
    replacement = env.image(case['pid'], eid, '新场景', 'scene', rgb=(40,60,80))['versionId']
    second_shot = case['plan']['shots'][-1]['id']
    wb.mark_image(eid, replacement, 'required', [second_shot],
                  requirement=dict(reason='采用新场景图', targetSegments=['G02']))
    with pytest.raises(ExecutorUnavailable, match='无法传入本次原图'):
        wb.retry_run(job['runId'], provider='antigravity')
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM run WHERE task_id=?', (job['taskId'],)).fetchone()[0] == 1
    assert not env.ag.calls and receipt.read_text() == original

    retry = wb.retry_run(job['runId'])
    assert retry['runId'] != job['runId']
    env.codex.script = [writer]
    env.drain(retry['runId'])
    assert sent[3:] == [('G02', replacement)] and receipt.read_text() == original
    version, = env.art(eid, 'prompts')['versions']
    assert [r['assetVersionId'] for r in version['content']['segments']['G02']['refs']] == [replacement]


def test_visual_revision_preserves_sound_after_ingest(tmp_path,monkeypatch):
    from test_video_groups import grouped_prompt_case
    from copy import deepcopy
    from workbench.officialh3 import audio_sections
    from workbench import videosegment
    from test_continuous_fixes import grouped_delivery
    c = grouped_prompt_case(tmp_path,monkeypatch,channel="fal")
    old = c.initial["content"]["segments"]
    original = old[c.sid]
    def rewrite(req):
        change = deepcopy(original["draft"])
        change["events"][1]["action"] = "He lifts his hat."
        change.update(soundscape="Only the sound of steady rain outside.", music="A violin.")
        return ExecOutcome(True, text=json.dumps(dict(draft=change)))
    v = c.submit("只改第二段画面",base=c.base,responses=[rewrite])
    result = c.wb._continuous_version(v["id"])["segments"]
    assert result[c.ids[0]]==old[c.ids[0]]
    entry = result[c.sid]
    assert entry["txt"] == original["txt"].replace("He yanks the hat.", "He lifts his hat.")
    assert entry["sound"] == original["sound"]
    assert entry["draft"]["soundscape"]==original["draft"]["soundscape"]
    assert entry["draft"]["music"]==original["draft"]["music"]
    with c.env.db() as db:
        item = json.loads(db.execute("SELECT fields FROM prompt_segment_result WHERE segment=? ORDER BY rowid DESC",
                                    (c.sid,)).fetchone()[0])
    assert item["segments"][c.sid]==entry
    assert "rain" not in audio_sections(entry["txt"])
    c.base=v["id"]
    did=grouped_delivery(c)["deliveryId"]
    root,_=videosegment.frozen_delivery(c.wb.store.root,did)
    published=next(item for item in json.loads((root/"episode.json").read_text())["segments"] if item["id"]==c.sid)
    assert (root/published["prompt"]).read_text()==entry["txt"]
    (trial,assets,_),adjustments=videosegment.prepare(c.wb.store.root,did,c.sid,[],{},tmp_path/"round-0")
    assert not adjustments and trial["prompt"]==entry["txt"]
    assert [r["assetId"] for r in trial["refs"]]==[r["assetVersionId"] for r in entry["refs"]]
    assert c.wb.verify_delivery(did)["ok"]


def test_next_request_sees_only_current_action(tmp_path, monkeypatch):
    from test_video_groups import grouped_prompt_case, edit_response
    c = grouped_prompt_case(tmp_path,monkeypatch)
    calls = []
    first = c.submit("只改第二段第2镜",base=c.base,
                     responses=[edit_response(calls,"He yanks the hat.","He lifts the hat.")])
    second = c.submit("只改第二段第1镜",base=first["id"],
                      responses=[edit_response(calls,"The dog taps key 9.","The dog pauses.")])
    text = c.wb._continuous_version(second["id"])["segments"][c.sid]["txt"]
    assert "He lifts the hat." in text and "The dog pauses." in text
    assert len(calls)==2 and "He yanks the hat." not in calls[1].prompt
    assert calls[1].prompt.count("He lifts the hat.")==1
    c.submit("修改第二段",base=second["id"],responses=[c.writer])
    assert "He yanks the hat." not in c.packets[0][1].prompt
    assert c.packets[0][1].prompt.count("He lifts the hat.")==1
    assert "He yanks the hat." in c.wb._continuous_version(c.base)["segments"][c.sid]["txt"]


@pytest.mark.parametrize("format_name", ["happywan","h3_official"])
def test_shot_edit_protects_literals_inside_quotes(format_name):
    from workbench.segmentintake import edit_shot
    from test_roleassembly import example
    from workbench.promptassembly import assemble
    spec, reply = example(format_name)
    shots = spec["assembly"]["windows"]
    source = assemble(reply,spec)["txt"].replace('"$10 Image 2"', '"LIVE CALL"')
    if format_name=="h3_official":
        shots[0]["txtAnchor"]=source.split("[Shot 1] ")[1].splitlines()[0]
    for before,after in (("LIVE CALL","CALL ENDED"), ("LIVE","PAST"), ('"LIVE CALL"','"LATER"')):
        with pytest.raises(ValueError,match="画面文字|锁定"):
            edit_shot(source,shots,["a"],[dict(before=before,after=after)])
    # The same restriction holds for a part of a spoken/sung line.
    dialogue = source.replace('"LIVE CALL"', '<d>[English] Here we go.</d>')
    spoken = [dict(s,txtAnchor=dialogue.split("[Shot 1] ")[1].splitlines()[0]) for s in shots]
    with pytest.raises(ValueError,match="锁定"):
        edit_shot(dialogue,spoken,["a"],[dict(before="we go",after="I go")])
    valid = edit_shot(source,shots,["a"],[dict(before="hands the sign",after="shows the clerk's sign")])
    assert valid==source.replace("hands the sign","shows the clerk's sign")
    if format_name=="happywan":
        revised = edit_shot(source,shots,["b"],[dict(before="The box slides.",after="The box tilts.")])
        assert revised==source.replace("The box slides.","The box tilts.")
        with pytest.raises(ValueError):
            edit_shot(source,shots,["b"],[dict(before="hands the sign",after="shows the sign")])


def test_reuse_compares_effective_action_and_scope():
    from workbench.segmentwriting import render, segment_basis
    from test_roleassembly import example
    from workbench.promptassembly import assemble
    from copy import deepcopy
    spec, reply = example("happywan")
    origin = assemble(reply,spec)
    def key(entry):
        text=render("prompts",dict(segments={"A":entry},notes="Look."))
        return segment_basis([dict(role="base_version",name="本段原稿",text=text)])
    stale = deepcopy(origin)
    stale["draft"]["events"][1]["action"]="Discarded action."
    assert key(origin)==key(stale)
    assert key(origin)!=key(dict(origin,txt=origin["txt"].replace("slides","rolls")))
    assert key(origin)!=key(dict(origin,refs=origin["refs"][::-1]))
    assert key(origin)!=key(dict(origin,beforeMute=dict(sections="Sound: A bell.")))


def test_compare_scoped_effective_inputs_and_exclusions():
    from workbench.segmentwriting import segment_basis
    from copy import deepcopy
    base=dict(txt="He turns.",sound=dict(dialogue=["Wait."]),beforeMute=dict(sections="A bell."),
              refs=[{"assetVersionId":"cup"},{"assetVersionId":"room"}],assembly=dict(roles=["cat"]),
              draft={"events":[{"action":"He jumps."}]})
    def key(entry,*,name="S10",duration=1000,display="seg-01",requirement="Keep the coat.",compact=False):
        rows=[dict(role="base_version",name="本段原稿",text=json.dumps(dict(segments={"B":entry},notes="Same."))),
              dict(role="plan_layout",name="layout.json",text=json.dumps(dict(layout=dict(segments=[
              dict(id="B",displayId=display)]),shots=[dict(id="S10",segment="B",duration_ms=duration)]),indent=None if compact else 2)),
              dict(role="director_decisions",name="要求",text=json.dumps([dict(code=display,text=requirement)]))]
        return segment_basis(rows,scope=dict(base="v1",target=[name],excluded=["S09"]))
    first=key(base)
    assert first==key(dict(base,draft={}),compact=True,display="seg-02")
    for other in (dict(base,txt="He runs."),dict(base,sound={}),dict(base,beforeMute={}),
                  dict(base,refs=base["refs"][::-1]),dict(base,assembly={"roles":["dog"]})):
        assert first!=key(other)
    assert len({first,key(base,name="S11"),key(base,duration=2000),key(base,requirement="Drop the coat.")})==4


@pytest.mark.parametrize("change",["registration","action","image"])
def test_changed_second_group_never_reopens_first_group(tmp_path,monkeypatch,change):
    from test_video_groups import grouped_prompt_case
    from helpers import saved_video_groups
    c=grouped_prompt_case(tmp_path,monkeypatch)
    def bad(req):
        assert list(json.loads(sections(req.prompt)["prompt_scaffold"]))==[c.sid]
        return ExecOutcome(True,text="{}")
    c.env.codex.script=[c.writer,bad,bad]
    job=c.wb.create_task(c.eid,"prompts","修改第一段和第二段",base_version_id=c.base,
        prompt_images=True,executor={"create":{"provider":"codex"}})
    c.env.drain(job["runId"])
    assert [k for k,_ in c.packets]==[c.ids[0]]
    plan=c.case["plan"]
    if change=="action":
        plan["shots"][-1]["action"]="抬爪敲铜铃"
    elif change=="image":
        image=c.env.image(c.case["pid"],c.eid,"新桌子","prop",rgb=(30,40,50))["versionId"]
        plan["shots"][-1]["startAssetId"]=image
    else:
        plan["decisionNotes"]=[dict(decision="登记号",status="applied",where="S01",quote="原文")]
    c.env.save_adopt(c.eid,"plan",plan,"changed-board")
    saved_video_groups(c.env,c.eid,[c.ids[:4],c.ids[4:]])
    c.env.codex.script=[c.writer]*2
    retry=c.wb.retry_run(job["runId"],command_id="retry-second")
    c.env.drain(retry["runId"])
    with c.env.db() as db:
        status,diagnostic=db.execute("SELECT status,diagnostic FROM run WHERE id=?",(retry["runId"],)).fetchone()
        assert status=="succeeded",diagnostic
    assert [k for k,_ in c.packets]==[c.ids[0],c.sid]
    packet=sections(c.packets[-1][1].prompt)
    if change=="action":
        assert json.loads(packet["plan_layout"])["shots"][-1]["action"]=="抬爪敲铜铃"
    if change=="image":
        assert image in {r["assetVersionId"] for r in json.loads(packet["prompt_scaffold"])[c.sid]["refs"]}
    assert c.wb.retry_run(job["runId"],command_id="retry-second")==retry
    assert len(c.packets)==2


def test_multiple_edits_preserve_literal_order_and_reject_duplicate_origins():
    from test_roleassembly import example
    from workbench.promptassembly import assemble
    from workbench.segmentintake import edit_shot,revision_windows
    spec,reply=example("happywan")
    shots=[dict(s,segment="B") for s in spec["assembly"]["windows"]]
    old=assemble(reply,spec)["txt"]
    quoted='"LIVE CALL" and <d>[English] Hello.</d>'
    source=old.replace('"$10 Image 2"',quoted).replace("The box slides.",'The box reads "LIVE CALL".')
    good=[dict(before="hands the sign",after="turns the sign"),
          dict(before="The box reads",after="The lid reads")]
    actual=edit_shot(source,shots,["a","b"],good)
    assert actual==source.replace("hands the sign","turns the sign").replace("The box reads","The lid reads")
    with pytest.raises(ValueError,match="锁定"):
        edit_shot(source,shots,["a"],[dict(before=quoted,after='<d>[English] Hello.</d> and "LIVE CALL"')])
    repeated=old.replace("The box slides.","A bell rings.").replace("hands the sign","A bell rings. A bell rings. hands the sign")
    with pytest.raises(ValueError,match="唯一"):
        edit_shot(repeated,shots,["a","b"],[dict(before="A bell rings.",after="A bell chimes.")],required=[])
    def target(request):
        return revision_windows({"shots":shots},{"segments":{"B":{"txt":source,"prompt_format":"happywan"}}},
                                {"promptSegments":["B"],"promptInstruction":request})["B"][0]
    with pytest.raises(ValueError,match="不能唯一"):
        target("只改 [Shot 1] 的动作")
    assert target("只改 [Shot 1] 中原镜 b 的动作")==["b"]
    assert target("只改 [Shot 1] 的原句“The box reads”")==["b"]
    assert target("只改 [Shot 1] 2–3 s 的动作")==["b"]
    with pytest.raises(ValueError):
        target("只改 [Shot 1] 1–3 s 的动作")
    with pytest.raises(ValueError):
        target("只改 [Shot 1] 中原镜 c 的动作")
