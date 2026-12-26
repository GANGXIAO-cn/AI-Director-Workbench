"""07: a failed card and the subsequent expert assignment share the same episode."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_revision_review import discussion
from workbench import assetnoteexpert, effectiveversions, localrevision, productionnotes
from workbench.continuous import Halt, UserChange
from workbench.db import transaction
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import draft, sections
from workbench.service import Workbench


def repair_with_notes(tmp_path, *, bad_map=False, specified=False):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    env.adopt_story(eid)
    env.save_adopt(eid, 'script', dict(scenes=[
        dict(id='场01', heading='外景 车站 日', action='乘客背着行李箱，高举印着“TICKET”的车票。')
    ]))
    env.save_adopt(eid, 'stress', dict(
        retelling='乘客进站', scope='场01', diagnosis='可拍', issues=[], options=[],
        productionNotes=[dict(id='P01', note='核对绳索和箱子的连接处。', sceneIds=['场01'])]))
    wb.open_stage(eid, 'asset_design')
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design', phase='draft')
    cards = {key: dict(id=key, title=key, kind='prop', description='原样', imagePrompt='原图' + key,
                       sceneIds=['场01'], dependsOn=[]) for key in ['box', 'hook', 'ticket', 'door']}
    calls = []

    def answer(req):
        header = wb.run_manifest(req.run_id)['manifest']
        kind = header.get('judgmentKind')
        key = header.get('localEdit', {}).get('id')
        calls.append(kind or key or 'draft')
        if kind == '采用决定':
            extra = {}
            if specified:
                response = dict(id='P01', owner='asset_design', status='pending', whereIds=['box'],
                                reason='核对本卡绳扣与箱盖的位置。')
                extra['reminderEdits'] = [dict(id='P01', field=localrevision.NOTES, whereIds=['box'],
                                               expectedResponse=response)]
            return discussion(req, action='revise', reason='只修三张卡。', assetIds=['box', 'hook', 'ticket'], **extra)
        if kind == assetnoteexpert.MAP_KIND:
            if req.model != 'changed-expert' and bad_map == 'transport':
                return ExecOutcome(False, error_class='schema', diagnostic='任务包格式错误')
            if req.model != 'changed-expert' and bad_map == 'envelope':
                return ExecOutcome(ok=True, text='{')
            if req.model != 'changed-expert' and bad_map == 'answer':
                return discussion(req, noteAssignments=[])
            material = json.loads(sections(req.prompt)['judgment_materials'])
            assert material['assets'][0]['imagePrompt'] == '原图box'
            return discussion(req, noteAssignments=[
                dict(id='P01', owner='asset_design', status='pending', whereIds=['box'], reason='核对绳扣')])
        if key:
            return draft(req, assets=[] if key == 'ticket' else [dict(cards[key], imagePrompt='已改' + key)])
        assert req.purpose == 'create' and header['stage'] == 'asset_design'
        return draft(req, strategy='lightweight', assets=list(cards.values()))

    for executor in (env.codex, env.claude, env.ag):
        executor.script = [answer] * 16
    with pytest.raises(UserChange):
        wb._continuous_stage(cid, 'asset_design')
    return env, eid, cid, calls


def check_release(env, eid, cid, calls):
    wb = env.wb
    art = env.art(eid, 'asset_design')
    first, box, hook = art['versions']
    assert art['adopted_version_id'] == first['id']
    assert calls == ['draft', '采用决定', 'box', 'hook', 'ticket', 'ticket', assetnoteexpert.MAP_KIND]
    assert not box['gate']['adoptable'] and not hook['gate']['adoptable']
    assert [a['imagePrompt'] for a in hook['content']['assets']] == ['已改box', '已改hook', '原图ticket', '原图door']
    cursor = wb._continuous_record(cid)['cursor']
    assert not cursor['queue'] and not cursor.get('nextRepair')
    assert not cursor.get('pendingAssetRelease')
    assert cursor['base']['asset_design'] == first['id']
    with env.db() as db:
        release = effectiveversions.receipt(db, first['id'])
        assert release['effectiveCount'] == 1
        assert release['assetBatch']['completedAssetIds'] == ['box', 'hook']
        assert release['assetBatch']['pendingAssetIds'] == ['ticket']
        assert db.execute('SELECT status FROM run WHERE id=?', (release['failedRun'],)).fetchone()[0] == 'failed'
        assert db.execute("SELECT count(*) FROM command WHERE kind='effective_release'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM command WHERE kind='asset_note_map'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM adoption WHERE version_id=?", (first['id'],)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM run WHERE status='queued'").fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM image_batch").fetchone()
        assert productionnotes.context(db, eid)['imageChecks'][0]['id'] == 'P01'
    assert env.images.sent == 0


def test_failed_card_with_unmapped_notes_uses_last_complete_list_once(tmp_path, monkeypatch):
    env, eid, cid, calls = repair_with_notes(tmp_path)
    wb = env.wb
    adopt = wb._adopt
    active = set()

    def watch(artifact, vid, *args, **kwargs):
        # Fail on the first back-edge rather than waiting for Python's recursion limit.
        assert vid not in active, '再次进入同一份清单的采用，旧返修单尚未退出'
        active.add(vid)
        try:
            return adopt(artifact, vid, *args, **kwargs)
        finally:
            active.remove(vid)

    monkeypatch.setattr(wb, '_adopt', watch)
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    for _ in range(2):
        wb._continuous_stage(cid, 'asset_design')
    check_release(env, eid, cid, calls)


def stop_at_worksheet(wb, monkeypatch):
    initialize = wb.initialize_asset_worksheet
    arrived = []

    def stop(eid, vid, command):
        initialize(eid, vid, command)
        arrived.append(vid)
        raise Halt()

    monkeypatch.setattr(wb, 'initialize_asset_worksheet', stop)
    return arrived


@pytest.mark.parametrize('point', ['selected', 'assignment_queued', 'expert_replied', 'assignment_saved', 'adopted'])
def test_restart_completes_the_same_selection_once(tmp_path, monkeypatch, point):
    env, eid, cid, calls = repair_with_notes(tmp_path)
    wb = env.wb
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    selection = wb._continuous_record(cid)['cursor']['pendingAssetRelease']
    if point == 'adopted':
        adopt = wb._adopt

        def after_adoption(*args, **kwargs):
            adopt(*args, **kwargs)
            raise Halt()

        with monkeypatch.context() as patch:
            patch.setattr(wb, '_adopt', after_adoption)
            cursor = wb._advance_continuous(cid)['cursor']
        assert cursor['base']['asset_design'] == selection and not cursor.get('pendingAssetRelease')
    elif point == 'assignment_queued':
        create = wb.create_task

        def crash_on_return(*args, **kwargs):
            issued = create(*args, **kwargs)
            assert issued['runId'] not in wb.pending_runs()
            raise Halt()

        with monkeypatch.context() as patch:
            patch.setattr(wb, 'create_task', crash_on_return)
            assert wb._advance_continuous(cid)['state'] == 'running'
        assert calls[-1] == 'ticket'
    elif point != 'selected':
        save = assetnoteexpert.keep_assignments

        def interrupt(*args, **kwargs):
            if point == 'assignment_saved':
                save(*args, **kwargs)
            raise Halt()

        with monkeypatch.context() as patch:
            patch.setattr(assetnoteexpert, 'keep_assignments', interrupt)
            assert wb._advance_continuous(cid)['state'] == 'running'
        assert calls[-1] == assetnoteexpert.MAP_KIND
    assert env.art(eid, 'asset_design')['adopted_version_id'] == (selection if point == 'adopted' else None)
    env.wb = wb = Workbench(wb.store.root, wb.executors, image_providers=wb.image_providers_map)
    assert not wb.pending_runs()
    assert wb.restart_continuous_runs() == [cid]
    arrived = stop_at_worksheet(wb, monkeypatch)
    result = wb._advance_continuous(cid)
    assert arrived == [selection], result['reason']
    check_release(env, eid, cid, calls)


def test_failed_card_keeps_a_specified_pending_check_on_the_same_original(tmp_path, monkeypatch):
    env, eid, cid, calls = repair_with_notes(tmp_path, specified=True)
    wb = env.wb
    arrived = stop_at_worksheet(wb, monkeypatch)
    result = wb._advance_continuous(cid)
    assert arrived == [env.art(eid, 'asset_design')['versions'][0]['id']], result['reason']
    assert calls == ['draft', '采用决定', 'box', 'hook', 'ticket', 'ticket']
    with env.db() as db:
        check, = productionnotes.context(db, eid)['imageChecks']
        assert check['id'] == 'P01' and check['row']['reason'] == '核对本卡绳扣与箱盖的位置。'
        assert db.execute("SELECT count(*) FROM command WHERE kind='asset_note_map'").fetchone()[0] == 1
    assert env.images.sent == 0


def test_interruption_while_retiring_does_not_commit_half_a_handoff(tmp_path, monkeypatch):
    env, eid, cid, calls = repair_with_notes(tmp_path)
    wb = env.wb
    retire = effectiveversions.handoff

    def stop_before_save(*args):
        retire(*args)
        raise Halt()

    with monkeypatch.context() as patch:
        patch.setattr(effectiveversions, 'handoff', stop_before_save)
        with pytest.raises(Halt):
            wb._expert_repair_step(cid)
    cursor = wb._continuous_record(cid)['cursor']
    assert cursor['queue'] == [cursor['runId']] and not cursor.get('pendingAssetRelease')
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM command WHERE kind='effective_release'").fetchone()
        assert not db.execute("SELECT 1 FROM ai_decision WHERE json_extract(detail,'$.recordKind')='effective_release'").fetchone()
    arrived = stop_at_worksheet(wb, monkeypatch)
    result = wb._advance_continuous(cid)
    assert len(arrived) == 1, result['reason']
    check_release(env, eid, cid, calls)


@pytest.mark.parametrize('bad_map', [False, 'answer'])
def test_only_the_requested_assignment_runs_with_an_unrelated_tail(tmp_path, bad_map):
    env, eid, cid, calls = repair_with_notes(tmp_path, bad_map=bad_map)
    wb = env.wb
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    art = env.art(eid, 'asset_design')
    job = wb.create_task(eid, 'asset_design', '稍后核对', command_id='later', discussion_only=True,
                         workspace_revision=art['revision'], bounded_judgment=dict(kind='另一次独立核对', materials={}))
    tail = job['runId']
    wb._continuous_cursor(cid, queue=[tail])
    if bad_map:
        with pytest.raises(Halt):
            wb._continuous_stage(cid, 'asset_design')
    else:
        wb._continuous_stage(cid, 'asset_design')
    cursor = wb._continuous_record(cid)['cursor']
    assert cursor['queue'] == [tail] and cursor['runId'] != tail
    assert calls.count(assetnoteexpert.MAP_KIND) == (2 if bad_map else 1)
    assert '另一次独立核对' not in calls
    assert bool(env.art(eid, 'asset_design')['adopted_version_id']) == (not bad_map)
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?', (tail,)).fetchone()[0] == 'queued'


def test_new_judgment_inputs_retire_only_the_outdated_assignment(tmp_path, monkeypatch):
    env, eid, cid, calls = repair_with_notes(tmp_path)
    wb = env.wb
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    with monkeypatch.context() as patch:
        def interrupt(*args, **kwargs):
            raise Halt()
        patch.setattr(wb, '_continuous_execute', interrupt)
        with pytest.raises(Halt):
            wb._continuous_stage(cid, 'asset_design')
    old, = wb._continuous_record(cid)['cursor']['queue']
    monkeypatch.setattr(assetnoteexpert, 'INSTRUCTION', assetnoteexpert.INSTRUCTION + '补充核对箱盖方向。')
    arrived = stop_at_worksheet(wb, monkeypatch)
    result = wb._advance_continuous(cid)
    assert len(arrived) == 1 and result['cursor']['runId'] != old, result['reason']
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?', (old,)).fetchone()[0] == 'stopped'
    check_release(env, eid, cid, calls)


def test_director_edit_while_assignment_is_queued_supersedes_the_old_selection(tmp_path, monkeypatch):
    env, eid, cid, calls = repair_with_notes(tmp_path)
    wb = env.wb
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    with monkeypatch.context() as patch:
        def interrupt(*args, **kwargs):
            raise Halt()
        patch.setattr(wb, '_continuous_execute', interrupt)
        with pytest.raises(Halt):
            wb._continuous_stage(cid, 'asset_design')
    queued = wb._continuous_record(cid)['cursor']
    old, = queued['queue']
    assert queued['pendingAssetRelease']
    wb._continuous_update(cid, state='paused')
    art = env.art(eid, 'asset_design')
    original = art['versions'][0]['content']
    changed = dict(original, assets=[dict(original['assets'][0], imagePrompt='导演指定蓝色木箱'),
                                     *original['assets'][1:]])
    manual = wb.save_manual(art['id'], None, changed, 'director-edit')['versionId']
    with transaction(wb.db_path) as db:
        wb._claim_resume(db, cid)
        assert db.execute('SELECT status FROM run WHERE id=?', (old,)).fetchone()[0] == 'stopped'
        assert not effectiveversions.prior_fallback(db, *effectiveversions.manuscripts(wb, db, art))
        assert not db.execute("SELECT 1 FROM command WHERE kind='asset_note_map'").fetchone()
    cursor = wb._continuous_record(cid)['cursor']
    assert not cursor.get('pendingAssetRelease') and not cursor['queue']
    assert cursor['userDrafts']['asset_design'] == manual
    assert not env.art(eid, 'asset_design')['adopted_version_id']
    assert assetnoteexpert.MAP_KIND not in calls and not env.images.sent


@pytest.mark.parametrize('already_answered', [False, True])
def test_old_stop_with_failed_head_and_queued_judgment(tmp_path, monkeypatch, already_answered):
    env, eid, cid, calls = repair_with_notes(tmp_path)
    wb = env.wb
    before = wb._continuous_record(cid)['cursor']['nextRepair']
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    selected = wb._continuous_record(cid)['cursor']['pendingAssetRelease']
    with env.db() as db:
        failed = effectiveversions.receipt(db, selected)['failedRun']

    def recreate_old_stop(owner, rid, **kwargs):
        cursor = wb._continuous_record(cid)['cursor']
        assert cursor['judgmentKind'] == assetnoteexpert.MAP_KIND
        cursor.pop('pendingAssetRelease')
        cursor.update(queue=[failed, rid], runId=failed, nextRepair=before)
        if rid not in cursor['ownedRuns']:
            cursor['ownedRuns'].append(rid)
        wb._continuous_update(cid, cursor=cursor, state='failed', reason='执行中断：RecursionError')
        raise Halt()

    with monkeypatch.context() as patch:
        patch.setattr(wb, '_continuous_execute', recreate_old_stop)
        with pytest.raises(Halt):
            wb._continuous_stage(cid, 'asset_design')
    stopped = wb._continuous_record(cid)['cursor']
    assignment = stopped['queue'][1]
    assert wb.continuous_view(eid)['run']['cursor']['phase'] != 'judgment'
    assert wb._continuous_record(cid)['cursor'] == stopped
    assert assignment not in wb.pending_runs()
    assert wb.restart_continuous_runs() == []
    assert calls[-1] == 'ticket'
    if already_answered:
        wb.execute_run(assignment)
    wb.save_stage_executor(env.art(eid, 'asset_design')['id'], 'create', 'antigravity', 'changed-model')
    arrived = stop_at_worksheet(wb, monkeypatch)
    result = wb.resume_continuous(cid, command_id='resume')
    assert arrived == [selected], result['reason']
    assert result['cursor']['runId'] == assignment
    check_release(env, eid, cid, calls)


@pytest.mark.parametrize('bad_map', ['transport', 'envelope', 'answer'])
def test_invalid_expert_response_cannot_release_a_manuscript(tmp_path, monkeypatch, bad_map):
    env, eid, cid, calls = repair_with_notes(tmp_path, bad_map=bad_map)
    wb = env.wb
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    arrived = stop_at_worksheet(wb, monkeypatch)
    result = wb._advance_continuous(cid)
    assert result['state'] in ('failed', 'waiting_external'), result['reason']
    assert result['cursor']['judgmentKind'] == assetnoteexpert.MAP_KIND
    assert result['cursor']['pendingAssetRelease'] and not result['cursor'].get('nextRepair')
    assert calls == ['draft', '采用决定', 'box', 'hook', 'ticket', 'ticket'] + [assetnoteexpert.MAP_KIND] * 2
    prior = list(calls)
    if result['state'] == 'waiting_external':
        assert wb.changed_continuous_runs(now=wb.clock()+61) == [cid]
        result = wb._advance_continuous(cid)
        assert result['state'] == 'waiting_external'
        wb.pause_continuous(cid)
    result = wb.resume_continuous(cid, command_id='resume-same-model')
    assert calls == prior + [assetnoteexpert.MAP_KIND]
    assert env.codex.calls[-1].model != 'changed-expert'
    prior = list(calls)
    assert not arrived and not env.images.sent
    assert not env.art(eid, 'asset_design')['adopted_version_id']
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM command WHERE kind='effective_release'").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM command WHERE kind='asset_note_map'").fetchone()
    if result['state'] == 'waiting_external':
        wb.pause_continuous(cid)
    wb.save_episode_expert(eid, 'codex', 'changed-expert')
    result = wb.resume_continuous(cid, command_id='resume-new-model')
    assert arrived == [env.art(eid, 'asset_design')['versions'][0]['id']], result['reason']
    assert calls == prior + [assetnoteexpert.MAP_KIND]
    assert env.codex.calls[-1].model == 'changed-expert'
    assert not result['cursor']['queue'] and not result['cursor'].get('pendingAssetRelease')


def test_mixed_appearance_does_not_freeze_props_or_lose_clothing(tmp_path):
    from workbench import imageproof
    env = Env(tmp_path)
    _, eid = env.new_episode()
    original = ('打头的是灰白色毛发的兔子，背着棕色行李箱；'
                '其后是两只毛色蓬松、背着帆布旅行包的绵羊，背着小行囊、系着素色小围巾的浣熊。'
                '检票员穿着红色上衣，胸前印有“CREW”，手持打孔钳。')
    with env.db() as db:
        protected = imageproof.role_passages(env.wb, db, eid, original)
    revised = original.replace('帆布旅行包', '行李箱').replace('小行囊', '行李箱').replace('手持打孔钳', '手举车票')
    imageproof.check_passages(protected, revised)
    imageproof.check_passages(protected, revised.replace('围巾的浣熊', '围巾并前爪高举车票的浣熊'))
    for fragment in ['灰白色毛发', '毛色蓬松', '素色小围巾', '红色上衣', 'CREW']:
        with pytest.raises(ValueError, match='逐字保留'):
            imageproof.check_passages(protected, revised.replace(fragment, '变更'))
