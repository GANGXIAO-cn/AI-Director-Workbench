"""T10/T15/T27: a review interrupted between scenes must keep both kinds of receipts."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_planwriting import make_shooting_episode
from test_revision_review import discussion
from workbench import planscenes
from workbench.continuous import UserChange
from workbench.executors.fake import draft, sections


SCENES = ['SC01', 'SC02', 'SC03']
TARGET = 'SC02-S01_S01'
MISSING = '只碰门板便松手，漏拍导演要求的向前推压。'
ACTION = '双爪抵住门板，向前推压，门板随之下沉。'


def _episode(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    env.save_adopt(eid, 'story', dict(title='开门', synopsis='阿福取钥匙，推开机关门，进屋。'), 'story')
    script = dict(scenes=[], shootingSegments=[])
    plan = dict(shots=[], segments=[], notes='')
    for index, scene in enumerate(SCENES, 1):
        segment = scene + '-S01'
        script['scenes'].append(dict(id=scene, heading='位置_' + scene, action='剧本_' + scene))
        script['shootingSegments'].append(dict(id=segment, sceneId=scene, order=index, duration_ms=6000,
                                               summary='任务_' + scene))
        plan['segments'].append(dict(id=segment, order=index, strategy='direct', purpose='本段_' + scene))
        for n in (1,2):
            action = '只碰门板便松手' if scene == 'SC02' and n == 1 else '动作_' + scene + str(n)
            plan['shots'].append(dict(id=segment + '_S0' + str(n), segment=segment,
                order=len(plan['shots'])+1, duration_ms=3000, action=action, visibleRoles=[], propStates={},
                origin=dict(scene=scene, line=action)))
    env.save_adopt(eid, 'script', script, 'script')
    env.prepare_stage(eid, 'plan')
    report, _ = env.save_adopt(eid, 'stress', dict(retelling='进屋', scope='本集', diagnosis='成立',
        issues=[], options=[], productionNotes=[dict(id='P01', note='门板与爪子的接触关系', sceneIds=SCENES)]), 'report')
    decision = wb.add_decision(eid, '必拍两爪向前推压门板', 'plan', 'scenes', ['SC02'], 'must-shoot')
    assert decision['code'] == 'D01'
    points = [dict(whereIds=[s+'-S01_S01'], reason='分项_'+s) for s in SCENES]
    plan['productionNoteResponses'] = [dict(id='P01', owner='plan', reportVersionId=report,
        status='applied', whereIds=[p['whereIds'][0] for p in points], reasonParts=points,
        reason='\n'.join(p['reason'] for p in points))]
    for n, scene in enumerate(SCENES):
        image = env.image(pid, eid, '用图_'+scene, 'prop', rgb=(n*50,50,20))['versionId']
        wb.mark_image(eid, image, 'required', [scene+'-S01_S01'], requirement=dict(reason='物件_'+scene),
                      command_id='image-'+scene)
    art = env.art(eid,'plan')
    vid = wb.save_manual(art['id'], art['adopted_version_id'], plan, 'candidate')['versionId']
    return env, eid, vid


def test_three_scene_reminder_restart_and_named_action_only(tmp_path, monkeypatch):
    env, eid, vid = _episode(tmp_path)
    wb = env.wb
    original = wb._continuous_version(vid)
    reviews = []
    leaks = []

    def check_scope(req, scene, step):
        for other in set(SCENES) - {scene}:
            markers = tuple(prefix+other for prefix in ('分项_', '剧本_', '本段_', '动作_', '物件_', '用图_'))
            for marker in markers:
                if marker in req.prompt:
                    roles = [role for role, text in sections(req.prompt).items() if marker in text]
                    leaks.append((step, scene, marker, roles))


    def review(req):
        packet = json.loads(sections(req.prompt)['reviewed_version'])
        scene = packet['reviewScene']
        reviews.append(scene)
        assert packet['reviewedSegments'] == [scene+'-S01']
        assert len(req.images) == 1
        assert '分项_'+scene in req.prompt and '剧本_'+scene in req.prompt
        assert ('必拍两爪向前推压门板' in req.prompt) == (scene == 'SC02')
        check_scope(req, scene, '独审')
        shot = packet['shots'][0]
        observation = dict(unit='shot',objectId=shot['id'], anchor='动作', evidence=shot['action'])
        issues = []
        if scene == 'SC02':
            issues.append(dict(location=observation, category='decision', decisionId='D01',
                               settingId=None, decision='return', reason=MISSING))
        return dict(decision='return' if issues else 'pass', observations=[observation], issues=issues)

    rid = wb.submit_review(vid, 'first-review')['runId']
    cid = run_record(env, eid, stage='plan')
    env.codex.script = [review, review]

    class PowerLoss(BaseException):
        pass

    # Interrupt after the second durable save and before any request for the third scene.
    key = planscenes.scene_cache_key
    def stop_before_third(scene):
        if scene == 'SC03':
            raise PowerLoss()
        return key(scene)
    with monkeypatch.context() as patch:
        patch.setattr(planscenes, 'scene_cache_key', stop_before_third)
        with pytest.raises(PowerLoss):
            wb._continuous_execute(cid, rid)
    assert reviews == ['SC01', 'SC02'] and len(env.codex.calls) == 2

    env = Env(tmp_path)
    wb = env.wb
    with env.db() as db:
        before = planscenes.scene_review_summary(db, eid, vid, store=wb.store)
    assert before['counts'] == dict(total=3, passed=1, needsRevision=1, pending=1)
    assert [s['status'] for s in before['scenes']] == ['passed', 'needs_revision', 'pending']
    [issue] = before['scenes'][1]['issues']
    assert (issue['objectId'],issue['reason']) == (TARGET,MISSING)

    env.codex.script = [review]
    wb._continuous_execute(cid)
    assert reviews == SCENES
    assert [r.purpose for r in env.codex.calls] == ['review']
    with env.db() as db:
        after = planscenes.scene_review_summary(db, eid, vid, store=wb.store)
    assert after['counts'] == dict(total=3, passed=2, needsRevision=1, pending=0)
    assert after['accounting']['firstReviewCalls'] == 3 and after['accounting']['reusedScenes'] == 2
    assert after['scenes'][1]['issues'][0]['reason'] == MISSING

    rulings = []
    def ruling(req):
        packet = json.loads(sections(req.prompt)['judgment_materials'])
        scene = packet['reviewScene']
        rulings.append(scene)
        check_scope(req, scene, '裁决')
        assert len(req.images) == 1 and '用图_'+scene in req.prompt
        if scene != 'SC02':
            assert MISSING not in req.prompt and '必拍两爪向前推压门板' not in req.prompt
            return discussion(req, action='adopt', reason='本场镜头已落实')
        assert '分场 SC02' in req.prompt and MISSING in req.prompt and '必拍两爪向前推压门板' in req.prompt
        return discussion(req, action='revise', segments=['SC02-S01'], reason='仅补导演点名的两爪推压',
                          anchors=[TARGET], shotFields={TARGET:['action']})

    def write(req):
        manifest = wb.run_manifest(req.run_id)['manifest']
        assert manifest['planShotFields'] == {TARGET:['action']}
        packet = json.loads(sections(req.prompt)['plan_batch'])
        assert [s['id'] for s in packet['segments']] == ['SC02-S01']
        assert not packet.get('previousHandoff')
        images = json.loads(sections(req.prompt)['plan_asset_inventory'])
        assert [im['name'] for im in images] == ['用图_SC02']
        check_scope(req, 'SC02', '写稿')
        return draft(req, shots=json.dumps([dict(id=TARGET, action=ACTION, sound='不允许改声音'),
                                             dict(id='SC02-S01_S02', action='不允许改邻镜')]))

    def accept(req):
        assert wb.run_manifest(req.run_id)['manifest'].get('judgmentKind') == '返修验收'
        assert '分场 SC02' in req.prompt and ACTION in req.prompt
        check_scope(req, 'SC02', '验收')
        return discussion(req, action='adopt', reason='第二场已补两爪推压，其他镜头沿用。')

    env.codex.script = [ruling, ruling, ruling, write, accept]
    version = next(v for v in env.art(eid, 'plan')['versions'] if v['id'] == vid)
    with pytest.raises(UserChange):
        wb._stage_ruling(cid, 'plan', version, wb.adoption_gate(vid))
    assert rulings == SCENES
    repair = wb._continuous_record(cid)['cursor']['nextRepair']
    assert repair['segments'] == ['SC02-S01']
    wb._expert_repair_step(cid)
    revised = env.art(eid, 'plan')['adopted_version_id']
    assert revised and revised != vid
    acceptance = wb.adoption_gate(revised)['revisionAcceptance']
    assert acceptance['checked'] == ['SC02-S01']
    assert acceptance['inherited'] == ['SC01-S01','SC03-S01']
    expected = dict(original, shots=[dict(s,action=ACTION) if s['id'] == TARGET else s for s in original['shots']])
    assert wb._continuous_version(revised) == expected
    assert len(env.codex.calls) == 6 and not env.codex.script and not env.ag.calls and not env.images.sent
    assert not any(a['stage']=='prompts' and a['versions'] for a in wb.episode_view(eid)['artifacts'])
    assert not leaks, leaks


def test_scene_draft_keeps_shared_and_unscoped_images_without_listing_other_designs(tmp_path):
    specs = [dict(id=sc+'-S01', order=i, sceneId=sc, duration_ms=6000)
             for i, sc in enumerate(SCENES, 1)]
    env, pid, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    cards = {'key': ['SC01'], 'door': ['SC02'], 'hall': ['SC03'],
             'shared': ['SC01','SC02'], 'anywhere': []}
    env.save_adopt(eid, 'asset_design', dict(strategy='lightweight', assets=[
        dict(id=key, kind='prop', title='卡片_'+key, description='设计_'+key, imagePrompt='画面_'+key,
             sceneIds=scenes) for key, scenes in cards.items()]), 'scoped-art')
    images = {key: env.image(pid, eid, '图片_'+key, 'prop', rgb=(20*n,50,60))['versionId']
              for n, key in enumerate([*cards, 'unbound', 'door_candidate'])}
    with env.db() as db:
        for key in cards:
            assert db.execute("UPDATE asset_need SET adopted_version_id=?,decision='reuse' "
                              "WHERE episode_id=? AND need_key=? AND removed=0",
                              (images[key], eid, key)).rowcount == 1
        db.execute("INSERT INTO asset_need_candidate SELECT id,? FROM asset_need "
                   "WHERE episode_id=? AND need_key='door'", (images['door_candidate'], eid))

    def write(req):
        batch = json.loads(sections(req.prompt)['plan_batch'])
        [segment] = batch['segmentIds']
        return draft(req, segments=json.dumps([dict(id=segment, strategy='flex', purpose='进屋')]),
                     shots=json.dumps([dict(segment=segment, duration_ms=3000, camera='中景', action=action,
                         attention='门板', txtAnchor=action, continuity='接上镜', visibleRoles=[], propStates={})
                         for action in ['门板下沉', '门板回弹']]))

    env.codex.script = [write] * 3
    run = wb.create_task(eid, 'plan', '分场写稿', command_id='draft')
    wb.execute_run(run['runId'])
    assert len(env.codex.calls) == 3 and len(env.art(eid, 'plan')['versions']) == 1
    for req, scene in zip(env.codex.calls, SCENES):
        inputs = sections(req.prompt)
        expected = {key for key, ids in cards.items() if not ids or scene in ids}
        design = json.loads(inputs['adopted_asset_design'])
        assert {card['id'] for card in design['assets']} == expected
        assert all(not card.get('sceneIds') or card['sceneIds'] == [scene] for card in design['assets'])
        assert 'otherAssets' not in design
        assert set(json.loads(inputs['plan_batch'])['allowedPropIds']) == expected
        sent = json.loads(inputs['plan_asset_inventory'])
        expected_images = expected | {'unbound'}
        if scene == 'SC02':
            expected_images.add('door_candidate')
        assert {item['id'] for item in sent} == {images[key] for key in expected_images}
        assert all('scope' not in item for item in sent)
