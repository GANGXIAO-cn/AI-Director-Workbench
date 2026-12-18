"""Manual and expert 07 share persisted, item-specific checks, never a writer self-report."""
import json

import pytest

from test_image_assess import fixture, reply
from test_continuous_wake import run_record
from workbench import assetnoteexpert as expert, imagenotes, productionnotes as pn
from workbench.errors import Rejected
from workbench.executors.fake import sections
from workbench.materialcontext import material_context


def _report(env, eid, note='门铃支撑须从原图可见，按铃动作由分镜安排。', key='P01', command='report'):
    report, _ = env.save_adopt(eid, 'stress', dict(
        retelling='阿福按铃', scope='场01', diagnosis='剧本已明确', issues=[], options=[],
        productionNotes=[dict(id=key, note=note, sceneIds=['场01'])]), command)
    return report


def _pending(reason='核对铜铃底座的支撑'):
    return dict(id='P01', owner='asset_design', status='pending', whereIds=['bell'], reason=reason)


def _assignment():
    return dict(id='P01', owner='plan', status='assigned', whereIds=[], reason='安排按铃动作')


@pytest.mark.parametrize('manual', [False, True])
def test_07_scope_comes_from_note_not_expert_or_prose(tmp_path, manual):
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    _report(env, eid)
    art = env.art(eid, 'asset_design')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], dict(notes='门铃位置'), 'candidate')['versionId']
    before = len(env.codex.calls)
    reason = '场01 的动作与场02 呼应，保留原文。'
    answer = dict(action='adopt', reason='分镜落实', noteAssignments=[
        dict(_assignment(), reason=reason, sceneIds=['场02']),
        dict(_assignment(), owner='prompts', reason='保留声音')])
    env.codex.script = [reply(answer), reply(answer)]
    if manual:
        wb.adopt(art['id'], vid, art['adopted_version_id'], 'adopt-07')
    else:
        cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
        wb._continuous_adopt(cid, 'asset_design', vid)
    assert len(env.codex.calls) == before + 1 and env.images.sent == 0
    assert '分场有别时附 sceneIds' not in env.codex.calls[-1].prompt
    assert env.art(eid, 'asset_design')['adopted_version_id'] == vid
    with env.db() as db:
        ctx = pn.model_context(db, eid)
    for stage, text in [('plan', reason), ('prompts', '保留声音')]:
        assigned, = pn.scoped_handoff(ctx, {'场01'}, stage)['assignments']
        assert assigned['reason'] == text and assigned['sceneIds'] == ['场01']
        assert not pn.scoped_handoff(ctx, {'场02'}, stage)['assignments']


def test_07_old_failed_scope_resumes_last_reply_without_another_order(tmp_path):
    from workbench.continuous import Halt
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    _report(env, eid)
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    with env.db() as db:
        basis = pn.context(db, eid)
    doc = basis['stages']['asset_design']
    notes = basis['notes']
    key = expert._stamp(sorted(expert._binding(eid, n, doc, notes) for n in notes))
    material = dict(productionNotes=notes, assets=doc['assets'])
    old = expert.INSTRUCTION.replace(expert.SYSTEM_SCOPE, expert.OLD_SCOPE)
    reason = '场01 接续场02 的动作'
    first = dict(_assignment(), sceneIds=['场01', '场02'])
    last = dict(first, reason=reason)
    env.codex.script = [reply(dict(noteAssignments=[r])) for r in (first, last)]
    before = len(env.codex.calls)
    with pytest.raises(Halt):
        wb._continuous_bounded_json(cid, expert.MAP_KIND, key, old, material,
                                    lambda a: expert.ruling_errors(a, doc, basis), stage='asset_design')
    assert len(env.codex.calls) == before + 2
    wb._continuous_update(cid, state='running')
    original = env.art(eid, 'asset_design')
    expert.prepare_current(wb, eid, cid)
    expert.prepare_current(wb, eid, cid)
    with env.db() as db:
        saved, = pn.model_context(db, eid)['assignments']
    assert saved['sceneIds'] == ['场01'] and saved['reason'] == reason
    receipt = wb._continuous_record(cid)['cursor']['judgmentReceipts'][expert.MAP_KIND + ':' + key]
    assert json.loads(receipt['attempts'][-1]['reply'])['noteAssignments'] == [last]
    assert receipt['runId'] == receipt['attempts'][-1]['actualRunId']
    assert len(env.codex.calls) == before + 2 and env.images.sent == 0
    assert env.art(eid, 'asset_design')['versions'] == original['versions']
    assert env.art(eid, 'asset_design')['adopted_version_id'] == original['adopted_version_id']


def test_07_scene_binding_preserves_distinct_legacy_scopes_and_rejects_bad_cards():
    notes = [dict(id='P01', sceneIds=['S03', 'S04'])]
    rows = [dict(_assignment(), sceneIds=['S03', 'S04']),
            dict(_assignment(), sceneIds=['S01', 'S04'], reason='拾卡只发生一次')]
    answer = dict(noteAssignments=rows)
    saved = expert.bind_scenes(answer, notes, legacy=True)
    assert [r['sceneIds'] for r in saved['noteAssignments']] == [['S03', 'S04'], ['S04']]
    assert expert.bind_scenes(answer, notes)['noteAssignments'][1]['sceneIds'] == ['S03', 'S04']
    assert rows[1]['sceneIds'] == ['S01', 'S04']
    for bad in (dict(_pending(), whereIds=['unknown']), dict(_assignment(), id='P99'),
                dict(_assignment(), reason=''), dict(_assignment(), owner='unknown')):
        bound = expert.bind_scenes(dict(noteAssignments=[bad]), notes)
        assert expert.ruling_errors(bound, dict(assets=[dict(id='bell')]), dict(notes=notes))


def _choose(env, eid, image, command, cid=None):
    need = env.wb._need(eid, 'bell')
    with env.db() as db:
        db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)', (need['id'], image))
    choice = dict(bell=dict(versionId=image, revision=need['revision']))
    return env.wb.adopt_asset_needs(eid, choice, command, continuous_id=cid)


def _checks(env, eid):
    with env.db() as db:
        return pn.context(db, eid)['imageChecks']


def test_manual_missing_07_mapping_and_selected_image_bound_to_director_choice(tmp_path):
    env, eid, first = fixture(tmp_path)
    wb = env.wb
    wb.save_episode_expert(eid, 'codex')
    before_map = env.art(eid, 'asset_design')
    report = _report(env, eid)
    calls = len(env.codex.calls)
    env.codex.script = [reply(dict(noteAssignments=[_pending(), _assignment()])),
                        reply(dict(action='use_existing', reason='底座可见，使用原图。',
                                   limitation='静态图不能证明手指按下。', usage='用分镜展示按动。'))]
    vid, _ = env.save_adopt(eid, 'asset_design', dict(notes='使用实景门铃。'), 'manual-07')
    assert len(env.codex.calls) == calls + 1
    assert _checks(env, eid)[0]['material']['requirement'] == _pending()['reason']
    assert not wb._continuous_version(vid).get('productionNoteResponses')
    assert not wb._need(eid, 'bell')['adopted_version_id']
    with env.db() as db:
        handoff = pn.context(db, eid)['stages']['asset_design']['productionNoteResponses']
        assert {r['owner'] for r in handoff} == {'asset_design', 'plan'}
        assert {r['reportVersionId'] for r in handoff} == {report}
    _choose(env, eid, first, 'manual-choice')
    need = wb._need(eid, 'bell')
    assert need['adopted_by'] == 'director' and need['adopted_version_id'] == first
    assert len(env.codex.calls) == calls + 2
    assert len(env.codex.calls[-1].images) == 1
    assert json.loads(sections(env.codex.calls[-1].prompt)['judgment_materials'])['imageIds'] == [first]
    check, = _checks(env, eid)
    assert check['resolved'] and not check['verified']
    assert check['detail']['limitation'] == '静态图不能证明手指按下。'
    with env.db() as db:
        context, = material_context(db, eid, [dict(assetVersionId=first, shots=[])])
        assert '用分镜展示按动' in context['imageNoteConclusions'][0]['reason']
    assert not expert.verify_manual(wb, eid)
    replay = wb.adopt(before_map['id'], vid, before_map['adopted_version_id'], 'manual-07adopt', and_continue=True)
    assert replay['adoptedVersionId'] == vid
    assert len(env.codex.calls) == calls + 2
    pid = wb.episode_view(eid)['episode']['project_id']
    second = env.image(pid, eid, '铜铃', 'prop')['versionId']
    env.codex.script = [reply(dict(action='verified', reason='原图显示实际支撑'))]
    _choose(env, eid, second, 'second-choice')
    check, = _checks(env, eid)
    assert check['verified'] and check['material']['cards'][0]['versionId'] == second
    assert len(env.codex.calls) == calls + 3
    _choose(env, eid, first, 'restore-choice')
    assert _checks(env, eid)[0]['resolved'] and not _checks(env, eid)[0]['verified']
    assert len(env.codex.calls) == calls + 3
    assert env.art(eid, 'asset_design')['adopted_version_id'] == vid
    assert env.images.sent == 0


def test_manual_07_no_request_without_unresolved_requirement(tmp_path):
    env, eid, image = fixture(tmp_path)
    before = len(env.codex.calls)
    _choose(env, eid, image, 'no-notes')
    report = _report(env, eid)
    env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[
        dict(_assignment(), reportVersionId=report)]), 'existing-map')
    assert not _checks(env, eid)
    assert len(env.codex.calls) == before


def test_same_note_card_two_checks_reuse_independently_and_never_override_a_director(tmp_path):
    env, eid, image = fixture(tmp_path)
    report = _report(env, eid)
    before = len(env.codex.calls)
    rows = [dict(_pending(reason), reportVersionId=report) for reason in ('看支撑', '看底座朝向')]
    env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=rows), 'split')
    assert len(env.codex.calls) == before
    env.codex.script = [reply(dict(action='verified', reason='支撑可见。')),
                        reply(dict(action='repair', finding='visible_defect', cardId='bell', where='底座左侧',
                                   observed='固定孔偏左。', expected='固定孔在右侧。', reason='核对朝向。'))]
    result = _choose(env, eid, image, 'check-pair')
    assert '底座左侧' in result['noteWarnings'][0]
    checks = _checks(env, eid)
    assert len(checks) == 2 and checks[0]['verified'] and not checks[1]['resolved']
    assert env.wb._need(eid, 'bell')['adopted_version_id'] == image
    assert expert.verify_manual(env.wb, eid) == result['noteWarnings']
    assert len(env.codex.calls) == before + 2 and env.images.sent == 0


def test_expert_07_normal_adoption_embeds_mapping_in_original_decision(tmp_path):
    env, eid, image = fixture(tmp_path)
    wb = env.wb
    _report(env, eid)
    art = env.art(eid, 'asset_design')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], dict(notes='补充门铃用途'), 'candidate')['versionId']
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(action='adopt', reason='支撑留待原图核验。',
                                   noteAssignments=[_pending(), _assignment()]))]
    wb._continuous_adopt(cid, 'asset_design', vid)
    assert len(env.codex.calls) == before + 1
    assert env.art(eid, 'asset_design')['adopted_version_id'] == vid
    assert len(_checks(env, eid)) == 1
    _choose(env, eid, image, 'auto-choice', cid)
    assert len(env.codex.calls) == before + 1
    env.codex.script = [reply(dict(action='verified', reason='图中金属底座清晰。'))]
    imagenotes.verify(wb, cid, eid)
    imagenotes.verify(wb, cid, eid)
    assert _checks(env, eid)[0]['verified'] and len(env.codex.calls) == before + 2


def test_manual_map_error_keeps_candidate_and_receipts_no_repeated_orders(tmp_path):
    env, eid, _ = fixture(tmp_path)
    _report(env, eid)
    art = env.art(eid, 'asset_design')
    wb = env.wb
    vid = wb.save_manual(art['id'], art['adopted_version_id'], dict(notes='门铃'), 'candidate')['versionId']
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(noteAssignments=[dict(_pending(), whereIds=['missing'])]))] * 2
    for command in ('first', 'retry'):
        with pytest.raises(Rejected, match='实际提醒'):
            wb.adopt(art['id'], vid, art['adopted_version_id'], command)
    assert len(env.codex.calls) == before + 2
    assert env.art(eid, 'asset_design')['adopted_version_id'] == art['adopted_version_id']
    assert not _checks(env, eid)


def test_identical_text_from_two_report_items_preserves_each_expert_order(tmp_path):
    env, eid, image = fixture(tmp_path)
    notes = [dict(id=key, note='看门铃支撑。', sceneIds=['场01']) for key in ('P01', 'P02')]
    env.save_adopt(eid, 'stress', dict(retelling='门铃', scope='场01', diagnosis='可拍', issues=[], options=[],
                                      productionNotes=notes), 'same-text')
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(noteAssignments=[_pending(), dict(_pending(), id='P02')])),
                        reply(dict(action='verified', reason='第一处底座可见。')),
                        reply(dict(action='use_existing', reason='沿用第二处。', limitation='底部遮挡。', usage='保持当前角度。'))]
    env.save_adopt(eid, 'asset_design', dict(notes='支撑'), 'two-sources')
    _choose(env, eid, image, 'choose-two')
    checks = _checks(env, eid)
    assert [c['id'] for c in checks] == ['P01', 'P02']
    assert len({c['signature'] for c in checks}) == 2
    assert checks[0]['verified'] and not checks[1]['verified'] and checks[1]['resolved']
    assert len(env.codex.calls) == before + 3 and env.images.sent == 0


def test_resume_old_adopted_list_recovers_only_missing_judgment_without_another_draft(tmp_path):
    env, eid, _ = fixture(tmp_path)
    _report(env, eid)
    wb = env.wb
    before = len(env.codex.calls)
    vid = env.art(eid, 'asset_design')['adopted_version_id']
    cid = run_record(env, eid, stage='assets', progressStage='assets')
    env.codex.script = [reply(dict(noteAssignments=[_pending(), _assignment()]))]
    expert.prepare_current(wb, eid, cid)
    expert.prepare_current(wb, eid, cid)
    assert len(_checks(env, eid)) == 1
    assert len(env.codex.calls) == before + 1
    assert env.art(eid, 'asset_design')['adopted_version_id'] == vid
    assert not wb._continuous_version(vid).get('productionNoteResponses')
    assert env.images.sent == 0


def test_missing_07_on_old_adopted_list_respects_paused_or_forward_only_work(tmp_path):
    env, eid, image = fixture(tmp_path)
    _report(env, eid)
    before = len(env.codex.calls)
    cid = run_record(env, eid, state='paused', stage='assets', progressStage='assets')
    _choose(env, eid, image, 'paused-director')
    assert not _checks(env, eid)
    with env.db() as db:
        db.execute("""UPDATE continuous_run SET state='running',cursor=json_set(cursor,'$.progressStage','plan')
                      WHERE id=?""", (cid,))
    expert.prepare_current(env.wb, eid, cid)
    assert len(env.codex.calls) == before and env.images.sent == 0


def test_07_draft_drops_writer_self_certification_and_binds_actual_upload(tmp_path):
    from workbench.executors.fake import draft
    from test_planwriting import make_shooting_episode
    env, pid, eid = make_shooting_episode(tmp_path, [
        dict(id='SEG01', order=1, sceneId='场01', duration_ms=5000, action='按铃')], initial_assets=False)
    wb = env.wb
    _report(env, eid)
    wb.open_stage(eid, 'asset_design')
    original = env.image(pid, eid, '原图', 'reference')['versionId']
    def write(req):
        return draft(req, strategy='lightweight', assets=[
            dict(id='bell', kind='prop', description='铜铃', imagePrompt='铜铃', evidenceStatus='verified'),
            dict(id='base', kind='prop', description='底座', imagePrompt='', sourceVersionIds=[original])],
            productionNoteResponses=[dict(_pending(), status='applied')])
    before = len(env.codex.calls)
    env.codex.script = [write, reply(dict(noteAssignments=[_pending()]))]
    job = wb.create_task(eid, 'asset_design', '整理素材清单', command_id='ai-cards')
    env.drain(job['runId'])
    with env.db() as db:
        row = db.execute('SELECT id,content FROM version WHERE source_run_id=?', (job['runId'],)).fetchone()
        run = dict(db.execute('SELECT status,reason,diagnostic,format_attempts FROM run WHERE id=?', (job['runId'],)).fetchone())
    assert row and not run['format_attempts'], run
    result = json.loads(row['content'])
    assert not result.get('productionNoteResponses')
    assert [item['evidenceStatus'] for item in result['assets']] == ['planned', 'provided']
    art = env.art(eid, 'asset_design')
    wb.adopt(art['id'], row['id'], art['adopted_version_id'], 'adopt-ai-cards')
    assert len(env.codex.calls) == before + 2 and len(_checks(env, eid)) == 1
    assert not wb._need(eid, 'base')['generation_requested']
    assert env.images.sent == 0


def test_registration_only_change_reuses_real_judgment_but_new_requirement_is_checked(tmp_path):
    env, eid, image = fixture(tmp_path)
    _report(env, eid)
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(noteAssignments=[_pending()])),
                        reply(dict(action='verified', reason='底座可见。'))]
    _choose(env, eid, image, 'first-image')
    assert _checks(env, eid)[0]['verified'] and len(env.codex.calls) == before + 2
    _report(env, eid, key='P09', command='renumber')
    card = env.wb._continuous_version(env.art(eid, 'asset_design')['adopted_version_id'])['assets'][0]
    env.save_adopt(eid, 'asset_design', dict(assets=[dict(card, title='门铃展示名')]), 'display-name')
    check, = _checks(env, eid)
    assert check['id'] == 'P09' and check['verified']
    assert len(env.codex.calls) == before + 2 and env.images.sent == 0
    _report(env, eid, note='核对铜铃底座按钮方向。', key='P09', command='changed')
    env.codex.script = [reply(dict(noteAssignments=[dict(_pending('核对按钮方向'), id='P09')])),
                        reply(dict(action='verified', reason='按钮在外侧。'))]
    env.save_adopt(eid, 'asset_design', dict(notes='改查按钮'), 'new-requirement')
    check, = _checks(env, eid)
    assert check['id'] == 'P09' and check['verified'] == '按钮在外侧。'
    assert len(env.codex.calls) == before + 4 and env.images.sent == 0


def test_director_image_still_requires_real_adopted_image_and_never_reorders(tmp_path):
    env, eid, image = fixture(tmp_path)
    report = _report(env, eid)
    env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[
        dict(_pending(), reportVersionId=report)]), 'pre-checked')
    cid = run_record(env, eid, stage='assets', progressStage='assets')
    _choose(env, eid, image, 'protected-director')
    before = len(env.codex.calls)
    def inspect(req):
        material = json.loads(sections(req.prompt)['judgment_materials'])
        assert material['imageIds'] == [image] and material['protectedCards'] == ['bell']
        assert len(req.images) == 1
        return reply(dict(action='use_existing', reason='按导演采用图制作。', limitation='底座右侧被挡。', usage='保持正面。'))(req)
    env.codex.script = [inspect]
    imagenotes.verify(env.wb, cid, eid)
    imagenotes.verify(env.wb, cid, eid)
    check, = _checks(env, eid)
    assert check['resolved'] and not check['verified']
    assert env.wb._need(eid, 'bell')['adopted_by'] == 'director'
    assert check['detail']['usage'] == '保持正面。'
    assert len(env.codex.calls) == before + 1 and env.images.sent == 0


@pytest.mark.parametrize('manual', [True, False])
def test_all_capped_cards_are_released_without_claiming_a_visual_review(tmp_path, monkeypatch, manual):
    from workbench import effectiveversions
    env, eid, image = fixture(tmp_path)
    report = _report(env, eid)
    env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[
        dict(_pending(), reportVersionId=report)]), 'pre-checked')
    cid = None if manual else run_record(env, eid, stage='assets', progressStage='assets')
    monkeypatch.setattr(effectiveversions, 'image_choice', lambda wb, db, eid, key: image)
    before = len(env.codex.calls)
    _choose(env, eid, image, 'full-cap', cid)
    for _ in range(2):
        if manual:
            expert.verify_manual(env.wb, eid)
        else:
            imagenotes.verify(env.wb, cid, eid)
    check, = _checks(env, eid)
    assert check['resolved'] and not check['verified']
    assert check['detail']['lockedCards'] == ['bell']
    assert 'usage' not in check['detail'] and 'limitation' not in check['detail']
    assert env.wb._need(eid, 'bell')['adopted_version_id'] == image
    assert len(env.codex.calls) == before and env.images.sent == 0


def test_manual_recovery_after_reply_and_provider_change_does_not_repeat_original_request(tmp_path, monkeypatch):
    from workbench.errors import Conflict
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    _report(env, eid)
    art = env.art(eid, 'asset_design')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], dict(notes='保留原清单'), 'pending-map')['versionId']
    before = len(env.codex.calls)
    original_save = expert.keep_assignments
    def recover_later(*args, **kwargs):
        raise Conflict('回执已返回，保存中断')
    env.codex.script = [reply(dict(noteAssignments=[_pending()]))]
    monkeypatch.setattr(expert, 'keep_assignments', recover_later)
    with pytest.raises(Conflict, match='保存中断'):
        wb.adopt(art['id'], vid, art['adopted_version_id'], 'resume-map')
    assert env.art(eid, 'asset_design')['adopted_version_id'] == art['adopted_version_id']
    wb.save_episode_expert(eid, 'antigravity')
    monkeypatch.setattr(expert, 'keep_assignments', original_save)
    wb.adopt(art['id'], vid, art['adopted_version_id'], 'resume-map')
    assert len(_checks(env, eid)) == 1
    assert len(env.codex.calls) == before + 1 and len(env.ag.calls) == 0


def test_expert_without_vision_receives_the_actual_review_for_the_selected_version(tmp_path):
    env, eid, image = fixture(tmp_path)
    report = _report(env, eid)
    env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[
        dict(_pending(), reportVersionId=report)]), 'old-pending')
    wb = env.wb
    wb.save_episode_expert(eid, 'antigravity')
    before = len(env.codex.calls)
    env.codex.script = [reply([dict(versionId=image, verdict='usable', observation='铃铛有金属支架。')])]
    def inspect(req):
        material = json.loads(sections(req.prompt)['judgment_materials'])
        assert not req.images and 'imageIds' not in material
        assert material['visualReview'][0]['versionId'] == image
        assert material['visualReview'][0]['observation'] == '铃铛有金属支架。'
        return reply(dict(action='verified', reason='可见支架。'))(req)
    env.ag.script = [inspect]
    result = _choose(env, eid, image, 'reviewed')
    assert not result.get('noteWarnings'), result
    assert _checks(env, eid)[0]['verified']
    assert not expert.verify_manual(wb, eid)
    assert len(env.codex.calls) == before + 1 and len(env.codex.calls[-1].images) == 1
    assert len(env.ag.calls) == 1 and env.images.sent == 0


def test_valid_handoff_cannot_hide_a_broken_pending_card_in_the_same_note(tmp_path):
    env, eid, image = fixture(tmp_path)
    report = _report(env, eid)
    handoff = dict(_assignment(), reportVersionId=report)
    old = dict(_pending(), reportVersionId=report, whereIds=['old-bell'])
    before = len(env.codex.calls)
    def repair(req):
        material = json.loads(sections(req.prompt)['judgment_materials'])
        assert material['pendingRequirements'] == [dict(id='P01', reason=old['reason'], whereIds=['old-bell'])]
        return reply(dict(noteAssignments=[_pending()]))(req)
    env.codex.script = [repair, reply(dict(action='verified', reason='可见金属支架。'))]
    vid, _ = env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[handoff, old]), 'old-card')
    assert env.wb._continuous_version(vid)['productionNoteResponses'] == [handoff, old]
    with env.db() as db:
        projected = pn.context(db, eid)['stages']['asset_design']['productionNoteResponses']
        assert projected == [handoff, dict(_pending(), reportVersionId=report)]
    _choose(env, eid, image, 'check-fixed')
    assert _checks(env, eid)[0]['verified']
    assert len(env.codex.calls) == before + 2 and env.images.sent == 0


def test_manual_upload_adoption_checks_the_real_original_once(tmp_path):
    env, eid, _ = fixture(tmp_path)
    report = _report(env, eid)
    wb = env.wb
    env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[
        dict(_pending(), reportVersionId=report)]), 'check-upload')
    pid = wb.episode_view(eid)['episode']['project_id']
    original = env.image(pid, eid, '门铃', 'reference', rgb=(140, 80, 20))['versionId']
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(action='verified', reason='上传的正面图可见支撑。'))]
    for _ in range(2):
        result = wb.use_uploaded_product(eid, 'bell', [original], 'same-upload')
        assert result['versionId'] == original
    check, = _checks(env, eid)
    assert check['verified'] and check['detail']['images'] == {'bell': original}
    assert len(env.codex.calls) == before + 1 and env.images.sent == 0
    assert json.loads(sections(env.codex.calls[-1].prompt)['judgment_materials'])['imageIds'] == [original]
