"""07 expert repairs through real dispatch, local merge and adoption, with fake models."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_revision_review import discussion
from workbench import effectiveversions, localrevision, productionnotes
from workbench.continuous import Halt, UserChange
from workbench.executors.fake import directed, draft, sections


CARDS = ['jar', 'lid', 'spoon']


def ordered_repair(tmp_path, *, rounds=1, bad_replies=0):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    env.adopt_story(eid)
    env.save_adopt(eid, 'script', dict(scenes=[
        dict(id='场01', heading='内景 便利店 夜', action='阿福进入商店。', dialogue='', sound='冰柜低鸣')
    ]))
    wb.set_optional_stage(eid, 'stress', True, '离线素材测试')
    wb.open_stage(eid, 'asset_design')
    cid = run_record(env, eid, stage='asset_design', phase='draft')
    cards = {key: dict(id=key, title=key, kind='prop', description='原样', imagePrompt='原图', dependsOn=[])
             for key in [*CARDS, 'shelf']}
    calls, decisions = [], []

    def answer(req):
        header = wb.run_manifest(req.run_id)['manifest']
        if header.get('judgmentKind') == '采用决定':
            decisions.append(json.loads(sections(req.prompt)['judgment_materials']))
            if len(decisions) <= rounds:
                scope = (dict(assetIds=CARDS) if len(decisions) == 1 else
                         dict(localEdit=[dict(field='assets', id=k) for k in CARDS]))
                return discussion(req, action='revise', reason='罐子、盖子和勺子的尺寸都需调整。', **scope)
        if header.get('localEdit', {}).get('field') == 'assets':
            key = header['localEdit']['id']
            calls.append(key)
            if key == 'lid' and calls.count(key) <= bad_replies:
                return draft(req, assets=[])
            # An extra, unrequested row in a model reply must not overwrite the shelf.
            return draft(req, assets=[dict(cards[key], imagePrompt=f'调整尺寸{len(decisions)}'),
                                      dict(cards['shelf'], imagePrompt='不应写入')])
        if not header.get('judgmentKind') and header['stage'] == 'asset_design' and req.purpose == 'create':
            return draft(req, strategy='lightweight', assets=list(cards.values()))
        return directed(req, 'codex')

    for executor in (env.codex, env.claude):
        executor.script = [answer] * 30
    with pytest.raises(UserChange):
        wb._continuous_stage(cid, 'asset_design')
    assert wb._continuous_record(cid)['cursor']['nextRepair']['assetIds'] == CARDS
    return env, eid, cid, calls, decisions


def test_only_complete_checklist_counts_and_resume_skips_saved_cards(tmp_path, monkeypatch):
    env, eid, cid, calls, decisions = ordered_repair(tmp_path)
    wb = env.wb
    save_cursor = wb._continuous_cursor

    def pause_after_first(run, **values):
        save_cursor(run, **values)
        if (values.get('nextRepair') or {}).get('completedAssetIds') == ['jar']:
            wb._continuous_update(run, state='paused')
            raise Halt()

    with monkeypatch.context() as patch:
        patch.setattr(wb, '_continuous_cursor', pause_after_first)
        with pytest.raises(Halt):
            wb._expert_repair_step(cid)
    first, partial = env.art(eid, 'asset_design')['versions']
    assert calls == ['jar'] and len(decisions) == 1
    assert not partial['gate']['adoptable'] and partial['gate']['assetBatchPending']
    assert partial['note'] == localrevision.CARD_PROGRESS
    wb._continuous_update(cid, state='running')
    wb._expert_repair_step(cid)
    art = env.art(eid, 'asset_design')
    versions = art['versions']
    assert calls == CARDS and len(decisions) == 2
    reviewed = [decisions[1]['edit'], *(p['edit'] for p in decisions[1]['otherPendingEdits'])]
    assert sorted(e['id'] for e in reviewed) == sorted(CARDS)
    assert [v['display_no'] for v in versions] == [1, 1, 1, 2]
    assert art['adopted_version_id'] == versions[-1]['id']
    for key, before, after in zip(CARDS, versions, versions[1:]):
        original = localrevision.index(before['content']['assets'])
        updated = localrevision.index(after['content']['assets'])
        assert list(original) == list(updated)
        assert [k for k in original if original[k] != updated[k]] == [key]
    with env.db() as db:
        assert effectiveversions.manuscripts(wb, db, art)[1] == [first['id'], versions[-1]['id']]
        assert not db.execute('SELECT 1 FROM image_batch').fetchone()


def test_second_whole_order_reaches_third_edition_only_on_last_card(tmp_path):
    env, eid, cid, calls, decisions = ordered_repair(tmp_path, rounds=2)
    wb = env.wb
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    wb._expert_repair_step(cid)
    wb._continuous_stage(cid, 'asset_design')
    art = env.art(eid, 'asset_design')
    versions = art['versions']
    assert calls == CARDS * 2 and len(decisions) == 2
    assert [v['display_no'] for v in versions] == [1, 1, 1, 2, 2, 2, 3]
    assert art['adopted_version_id'] == versions[-1]['id']
    with env.db() as db:
        record = effectiveversions.receipt(db, versions[-1]['id'])
        assert record['validVersions'] == [versions[i]['id'] for i in (0, 3, 6)]
        assert record['effectiveCount'] == 3 and not record['failedRun']


@pytest.mark.parametrize('bad_replies', [1, 2])
def test_card_correction_keeps_the_order_and_failed_batch_keeps_last_full_list(tmp_path, bad_replies):
    env, eid, cid, calls, decisions = ordered_repair(tmp_path, bad_replies=bad_replies)
    wb = env.wb
    if bad_replies == 1:
        wb._expert_repair_step(cid)
        art = env.art(eid, 'asset_design')
        assert calls == ['jar', 'lid', 'lid', 'spoon'] and len(decisions) == 2
        assert art['adopted_version_id'] == art['versions'][-1]['id']
        with env.db() as db:
            assert len(effectiveversions.manuscripts(wb, db, art)[1]) == 2
        return
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)
    wb._continuous_stage(cid, 'asset_design')
    art = env.art(eid, 'asset_design')
    first, progress = art['versions']
    assert calls == ['jar', 'lid', 'lid'] and len(decisions) == 1
    assert art['adopted_version_id'] == first['id'] and not progress['gate']['adoptable']
    with env.db() as db:
        assert effectiveversions.manuscripts(wb, db, art)[1] == [first['id']]
        record = effectiveversions.receipt(db, first['id'])
        assert record['failedOrder']['scope']['assetIds'] == CARDS
        assert record['assetBatch']['completedAssetIds'] == ['jar']
        assert record['assetBatch']['pendingAssetIds'] == ['lid', 'spoon']
        reason = record['remainingIssues'][-1]['reason']
        assert record['diagnostic'] and record['diagnostic'] in reason
        assert all(key in reason for key in CARDS)


@pytest.mark.parametrize('pause', [
    None, 'last_card_saved', 'before_registration', 'first_note_saved', 'between_notes',
    'after_registration', 'order_cleared',
])
def test_third_checklist_keeps_exact_registrations_across_interruptions(tmp_path, monkeypatch, pause):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    env.adopt_story(eid)
    env.save_adopt(eid, 'script', dict(scenes=[
        dict(id='场01', heading='内景 便利店 夜', action='阿福进入商店。', dialogue='', sound='冰柜低鸣')
    ]))
    responses = [
        dict(id='P01', owner='asset_design', status='pending', whereIds=['jar'], reason='检查罐口与盖子能否吻合'),
        dict(id='P02', owner='asset_design', status='pending', whereIds=['lid'], reason='检查盖面刻纹'),
    ]
    report, _ = env.save_adopt(eid, 'stress', dict(
        scope='场01', retelling='阿福进店。', diagnosis='剧本已明确', issues=[], options=[],
        productionNotes=[dict(id=r['id'], sceneIds=['场01'], note=r['reason']) for r in responses]))
    wb.open_stage(eid, 'asset_design')
    cid = run_record(env, eid, stage='asset_design', phase='draft')
    cards = {key: dict(id=key, title=key, kind='prop', description='原样', imagePrompt='原图',
                       dependsOn=[], sceneIds=['场01']) for key in CARDS}
    calls = []

    def answer(req):
        header = wb.run_manifest(req.run_id)['manifest']
        kind = header.get('judgmentKind')
        if kind:
            calls.append(kind)
        if kind == '采用决定':
            if calls.count(kind) == 1:
                return discussion(req, action='revise', assetIds=['spoon'], reason='勺子改长一点。')
            edits = [dict(id=r['id'], field=localrevision.NOTES, whereIds=r['whereIds'], expectedResponse=r)
                     for r in responses]
            return discussion(req, action='revise', assetIds=['jar', 'lid'], reminderEdits=edits,
                              reason='调大罐子和盖子，再登记两项实图待验。')
        if header.get('localEdit', {}).get('field') == 'assets':
            key = header['localEdit']['id']
            calls.append(key)
            return draft(req, assets=[dict(cards[key], imagePrompt='更新' + key)])
        if not kind and header['stage'] == 'asset_design' and req.purpose == 'create':
            return draft(req, strategy='lightweight', assets=list(cards.values()))
        return directed(req, 'codex')

    for executor in (env.codex, env.claude):
        executor.script = [answer] * 30
    with pytest.raises(UserChange):
        wb._continuous_stage(cid, 'asset_design')
    with pytest.raises(UserChange):
        wb._expert_repair_step(cid)

    save = wb._continuous_cursor

    def interrupt(run, **values):
        order = values.get('nextRepair') or {}
        count = len(order.get('completedReminderItems', []))
        point = None
        if order.get('bodyCompletedVersion'):
            point = ['before_registration', 'between_notes', 'after_registration'][count]
        elif 'nextRepair' in values and not order:
            point = 'order_cleared'
        # In these windows the database transaction committed, but the cursor has not yet advanced.
        if (pause, point) in [('last_card_saved', 'before_registration'), ('first_note_saved', 'between_notes')]:
            wb._continuous_update(run, state='paused')
            raise Halt()
        save(run, **values)
        if pause == point:
            wb._continuous_update(run, state='paused')
            raise Halt()

    if pause:
        with monkeypatch.context() as patch:
            patch.setattr(wb, '_continuous_cursor', interrupt)
            with pytest.raises(Halt):
                wb._expert_repair_step(cid)
        assert wb._continuous_record(cid)['state'] == 'paused'
        assert not env.art(eid, 'asset_design')['adopted_version_id']
        wb._continuous_update(cid, state='running')
    wb._expert_repair_step(cid)
    wb._continuous_stage(cid, 'asset_design')
    wb._continuous_stage(cid, 'asset_design')
    art = env.art(eid, 'asset_design')
    assert calls == ['采用决定', 'spoon', '采用决定', 'jar', 'lid']
    versions = art['versions']
    assert [v['display_no'] for v in versions] == [1, 2, 2, 3, 3, 3]
    final = versions[-1]['id']
    assert art['adopted_version_id'] == final
    expected = [dict(r, reportVersionId=report) for r in responses]
    assert wb._continuous_version(final) == dict(wb._continuous_version(versions[3]['id']),
                                              productionNoteResponses=expected)
    with env.db() as db:
        decision = effectiveversions.receipt(db, final)
        assert decision['effectiveCount'] == 3
        assert decision['validVersions'] == [versions[i]['id'] for i in (0, 1, 5)]
        assert not effectiveversions.receipt(db, versions[3]['id'])
        assert productionnotes.context(db, eid)['stages']['asset_design'][localrevision.NOTES] == expected
        assert db.execute("SELECT count(*) FROM command WHERE kind='registration'").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM command WHERE kind='effective_release'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM adoption WHERE version_id=?", (final,)).fetchone()[0] == 1
    assert env.images.sent == 0
