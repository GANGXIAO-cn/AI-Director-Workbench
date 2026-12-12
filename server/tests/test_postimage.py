"""Expert 07 only. Real worker and receipt paths, simulated pictures and reviewers."""
import json

import pytest

from test_asset_note_expert import _checks, _choose, _pending, _report
from test_continuous_wake import run_record
from test_image_assess import assessment, fixture, reply
from workbench import imagenotes
from workbench.executors.fake import sections


def selected_image(tmp_path):
    env, eid, vid = fixture(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    need = wb._need(eid, 'bell')
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (need['id'],vid))
    wb.adopt_asset_needs(eid, {'bell':dict(versionId=vid, revision=need['revision'])},
                         'select-bell', continuous_id=cid)
    return env, eid, vid, cid


@pytest.mark.parametrize('defect,retained', [
    ('门牌上的 CLOSED 写成 CLOSEO', ''),
    ('胸前 MILO 少了一个字母', ''),
    ('画面出现中文', ''),
    ('门牌文字拼写错误，门牌本体缺失', '门牌本体缺失'),
    ('胸字错误且角色身份错配', '角色身份错配'),
    ('服装款式明显不符', '服装款式明显不符'),
])
def test_expert_assessment_and_selection_exclude_only_lettering(tmp_path, monkeypatch, defect, retained):
    env, eid, vid, cid = selected_image(tmp_path)
    wb = env.wb
    prompts, repairs = [], []
    def assess(req):
        prompts.append(req.prompt)
        return reply([dict(versionId=vid,verdict='blocked',defect=defect,minor=['胸字拼写错误','毛色略深'])])(req)
    def decide(req):
        prompts.append(sections(req.prompt)['judgment_instruction'])
        return reply({vid:dict(action='repair',reason=defect)})(req)
    def repair(_cid, _eid, review, entry):
        repairs.append((entry[0],entry[1][0]['text']))
    monkeypatch.setattr(wb, '_repair_review_image', repair)
    env.codex.script = [assess,decide]
    for _ in range(2):
        wb._episode_image_review(cid,eid,wb.asset_worksheet(eid)['rows'])
    assert repairs == ([('bell',retained)] if retained else [])
    assert len(prompts) == 2 and all('不核对画面文字' in p for p in prompts)
    assert wb._need(eid,'bell')['adopted_version_id'] == vid and env.images.sent == 0
    [item] = wb.image_assessments(eid, 'bell')
    assert item['verdict'] == ('blocked' if retained else 'usable')
    assert [i['text'] for i in item['body']['critical']] == ([retained] if retained else [])
    assert [i['text'] for i in item['body']['minor']] == ['毛色略深']
    review = wb._continuous_record(cid)['cursor']['episodeImageReview']
    assert review['decisions'][vid]['action'] == ('repair' if retained else 'use')


def test_expert_observation_method_is_scoped_and_manual_method_stays_intact(tmp_path):
    from workbench.methodpack import frozen_methods
    env, eid, vid, cid = selected_image(tmp_path)
    wb = env.wb
    before = len(env.codex.calls)
    env.codex.script = [reply([assessment(vid)]), reply([assessment(vid)])]
    for automatic in (True,False):
        wb.assess_images(eid,[vid],'obs-'+str(automatic),need_key='bell',
                         context=dict(observationOnly=True),continuous_id=cid if automatic else None)
        item = wb.image_assessments(eid,'bell')[-1]
        manifest = wb.run_manifest(item['run_id'])['manifest']
        inputs = [e for e, _ in frozen_methods(manifest) if e['name']=='image_assess.md']
        assert len(inputs) == 1
        actual = wb.store.read_blob(inputs[0]['sha256']).decode()
        assert ('原服装文字' in actual) == (not automatic)
        assert ('不核对画面文字' in env.codex.calls[-1].prompt) == automatic
        assert item['body']['recordKind'] == 'observation'
        assert item['body']['observation'] == '铜制门铃位于木门上'
    assert len(env.codex.calls) == before + 2 and env.images.sent == 0


def test_mixed_reminder_reuses_only_identical_physical_requirement_and_image(tmp_path):
    from workbench.continuous import UserChange
    env, eid, image = fixture(tmp_path)
    wb = env.wb
    reviews = []
    def inspect(req):
        material = json.loads(sections(req.prompt)['judgment_materials'])
        reviews.append((material['imageIds'],material['requirement']))
        assert material['note']['note'] == material['requirement']
        assert '无中文' not in json.dumps(material,ensure_ascii=False)
        return reply(dict(action='verified',reason='本图底座支撑和朝向清晰'))(req)
    def change(n, text):
        report = _report(env,eid,note=text,command='report-'+str(n))
        env.save_adopt(eid,'asset_design',dict(productionNoteResponses=[
            dict(_pending(text),reportVersionId=report)]),'design-'+str(n))
        if n==1:
            return run_record(env,eid,stage='asset_design',progressStage='asset_design')
        with pytest.raises(UserChange):
            wb._continuous_checkpoint(cid)
        return cid
    cid = change(1,'底座有支撑且画面无中文')
    _choose(env,eid,image,'first',cid)
    env.codex.script = [inspect]*3
    imagenotes.verify(wb,cid,eid)
    assert reviews == [([image],'底座有支撑')]
    cid = change(2,'底座有支撑且画面无文字')
    assert wb._need(eid,'bell')['adopted_version_id'] == image
    imagenotes.verify(wb,cid,eid)
    assert reviews == [([image],'底座有支撑')]
    assert _checks(env,eid)[0]['detail']['inheritedFrom']
    cid = change(3,'底座朝向门外且画面无文字')
    imagenotes.verify(wb,cid,eid)
    assert reviews[-1] == ([image],'底座朝向门外') and len(reviews)==2
    pid = wb.episode_view(eid)['episode']['project_id']
    second = env.image(pid,eid,'另一张底座','prop')['versionId']
    _choose(env,eid,second,'second',cid)
    imagenotes.verify(wb,cid,eid)
    assert reviews[-1] == ([second],'底座朝向门外') and len(reviews)==3
    assert env.images.sent==0


def test_mixed_reminder_spelling_complaint_is_not_a_repair_or_verification(tmp_path):
    env,eid,image = fixture(tmp_path)
    report = _report(env,eid,note='底座有支撑且画面无中文')
    env.save_adopt(eid,'asset_design',dict(productionNoteResponses=[
        dict(_pending('核对底座支撑'),reportVersionId=report)]),'check-base')
    cid = run_record(env,eid,stage='asset_design')
    _choose(env,eid,image,'first',cid)
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(action='repair',finding='visible_defect',cardId='bell',where='门铃右侧',
                                   observed='画面出现中文',expected='画面无中文',reason='去除中文'))]
    imagenotes.verify(env.wb,cid,eid)
    [result] = _checks(env,eid)
    assert result['resolved'] and not result['verified']
    assert result['detail']['action']=='use_existing'
    assert len(env.codex.calls)==before+1 and env.images.sent==0
    assert env.wb._need(eid,'bell')['adopted_version_id'] == image


def test_direct_observation_preserves_source_without_authorizing_text_repair(tmp_path):
    from test_progress_and_image_assess_recovery import _text_reply
    env,eid,image,cid = selected_image(tmp_path)
    wb = env.wb
    raw = '门铃固定在门框上。\n门牌写成了 “CLOSEO”，不影响门铃的支撑关系。'
    before = len(env.codex.calls)
    env.codex.script = [_text_reply(raw)]
    for _ in range(2):
        [item] = wb.assess_images(eid,[image],'backfill-state',need_key='bell',
                                  context=dict(observationOnly=True),continuous_id=cid)
        assert item['verdict']=='observation' and item['observation']==raw
        assert not item['critical'] and not item['minor'] and not item['recommendRequired']
    assert len(env.codex.calls)==before+1 and env.images.sent==0
    assert len(wb.image_assessments(eid,'bell'))==1
    assert wb._need(eid,'bell')['adopted_version_id']==image


@pytest.mark.parametrize('text,physical', [
    ('门牌缺失和文字错误', '门牌缺失'),
    ('画面无中文且门牌本体缺失', '门牌本体缺失'),
    ('胸字拼错但服装款式明显不符', '服装款式明显不符'),
    ('画面无文字、无标签', ''),
    ('有文字的门牌悬空', '有文字的门牌悬空'),
])
def test_unrelated_visible_defects_survive_legacy_lettering_clauses(text,physical):
    from workbench.postimage import visual_part
    assert visual_part(text)==physical


@pytest.mark.parametrize('note,expert_calls,manual_calls', [
    ('画面无中文', 0, 1),
    ('底座有支撑且画面无中文', 1, 1),
    ('底座有支撑', 1, 0),
])
def test_manual_review_reuses_only_the_full_expert_scope(tmp_path, note, expert_calls, manual_calls):
    from workbench import assetnoteexpert
    env,eid,image = fixture(tmp_path)
    wb = env.wb
    report = _report(env,eid,note=note)
    env.save_adopt(eid,'asset_design',dict(productionNoteResponses=[
        dict(_pending(note),reportVersionId=report)]),'scope-check')
    cid = run_record(env,eid,stage='asset_design')
    _choose(env,eid,image,'first',cid)
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(action='verified',reason='已核对底座'))]*expert_calls
    imagenotes.verify(wb,cid,eid)
    [check] = _checks(env,eid)
    assert check['resolved'] and len(env.codex.calls)==before+expert_calls
    wb._continuous_update(cid,state='done')
    seen = []
    def manual(req):
        packet = json.loads(sections(req.prompt)['judgment_materials'])
        seen.append((packet['note']['note'],packet['imageIds']))
        return reply(dict(action='verified',reason='手动核对完整提醒'))(req)
    env.codex.script = [manual]*manual_calls
    for _ in range(2):
        assert not assetnoteexpert.verify_manual(wb,eid,selected=['bell'])
    assert seen==[(note,[image])]*manual_calls
    assert len(env.codex.calls)==before+expert_calls+manual_calls and env.images.sent==0
    with env.db() as db:
        result = assetnoteexpert.manual_result(db,eid,check['signature'])
    assert bool(result)==bool(manual_calls)
    assert wb._need(eid,'bell')['adopted_version_id']==image
