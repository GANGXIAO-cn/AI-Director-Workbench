"""Scoped 07/08 requests through real authoring, validation and adoption, with fake dispatch."""
import json

import pytest

from test_planwriting import make_shooting_episode
from workbench.errors import Conflict
from workbench.executors.fake import draft, sections


@pytest.fixture
def episode(tmp_path):
    specs = [
        dict(id='SEG01', order=1, sceneId='S01', duration_ms=5000, action='递盘'),
        dict(id='SEG02', order=2, sceneId='S02', duration_ms=5000, action='上车'),
    ]
    return make_shooting_episode(tmp_path, specs)


def version(env, job):
    with env.db() as db:
        run = db.execute('SELECT * FROM run WHERE id=?', (job['runId'],)).fetchone()
        assert run['status'] == 'succeeded', (run['reason'], run['diagnostic'])
        return dict(db.execute('SELECT * FROM version WHERE source_run_id=?', (job['runId'],)).fetchone())


def open_job(env, eid, base, field, key, command, stage='asset_design', **scope):
    return env.wb.create_task(
        eid,
        stage,
        '局部修订',
        base_version_id=base,
        local_edit=dict(field=field, id=key, **scope),
        command_id=command,
    )


def edit_card(key, desc):
    def write(req):
        data = json.loads(sections(req.prompt)['local_material'])
        card = next(a for a in data['cards'] if a['id'] == key)
        assert 'adopted_script' not in sections(req.prompt)
        return draft(req, assets=json.dumps([dict(card, description=desc)], ensure_ascii=False))

    return write


@pytest.mark.parametrize('includes_target', [True, False])
def test_card_revision_uses_only_the_named_card(episode, includes_target):
    env, _, eid = episode
    base = env.art(eid, 'asset_design')['adopted_version_id']
    original = env.wb._continuous_version(base)
    job = open_job(env, eid, base, 'assets', 'lobster_platter', 'card-scope')

    def write(req):
        first, second = original['assets']
        cards = [dict(second, description='越界修改')]
        if includes_target:
            cards.append(dict(first, description='白色盘子'))
        return draft(req, assets=json.dumps(cards), notes='越界备注',
                     productionNoteResponses='不是登记格式', extraField='无关字段')

    calls = len(env.codex.calls)
    env.codex.script = [write, write]
    env.drain(job['runId'])
    if includes_target:
        saved = json.loads(version(env, job)['content'])
        assert saved == dict(original, assets=[dict(original['assets'][0], description='白色盘子'), original['assets'][1]])
        assert len(env.codex.calls) == calls + 1
    else:
        with env.db() as db:
            assert db.execute('SELECT status FROM run WHERE id=?', (job['runId'],)).fetchone()[0] == 'failed'
            assert not db.execute('SELECT 1 FROM version WHERE source_run_id=?', (job['runId'],)).fetchone()


def test_disjoint_cards_concurrent_adopt_and_replay(episode):
    env, _, eid = episode
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    first = open_job(env, eid, base, 'assets', 'lobster_platter', 'one')
    second = open_job(env, eid, base, 'assets', 'tour_bus', 'two')
    env.codex.script = [edit_card('tour_bus', '绿色巴士'), edit_card('lobster_platter', '白色盘子')]
    wb = env.wb
    env.drain(second['runId'])
    b = version(env, second)
    wb.adopt(art['id'], b['id'], base, 'adopt-two')
    before = wb.asset_worksheet(eid)['rows']
    env.drain(first['runId'])
    a = version(env, first)
    assert a['base_id'] == b['id']
    assert [c['description'] for c in json.loads(a['content'])['assets']] == ['白色盘子', '绿色巴士']
    result = wb.adopt(art['id'], a['id'], b['id'], 'adopt-one')
    assert wb.adopt(art['id'], a['id'], b['id'], 'adopt-one') == result
    assert open_job(env, eid, base, 'assets', 'lobster_platter', 'one') == first
    after = wb.asset_worksheet(eid)['rows']
    assert before[1] == after[1]
    assert after[0]['revision'] == before[0]['revision'] + 1
    assert len(env.codex.calls) == 2


def test_stale_same_card_no_overwrite(episode):
    env, _, eid = episode
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    jobs = [open_job(env, eid, base, 'assets', 'tour_bus', str(i)) for i in (1, 2)]
    env.codex.script = [edit_card('tour_bus', '蓝色大巴')]
    env.drain(jobs[1]['runId'])
    env.drain(jobs[0]['runId'])
    with env.db() as db:
        assert db.execute('SELECT reason FROM run WHERE id=?', (jobs[0]['runId'],)).fetchone()[0] == '局部修订依据已变化'
    assert len(env.codex.calls) == 1
    assert env.art(eid, 'asset_design')['versions'][-1]['id'] == version(env, jobs[1])['id']


def note_setup(env, eid):
    note = dict(id='P01', note='盘子盛龙虾', sceneIds=['S01'])
    report = dict(retelling='复述', scope='本集', diagnosis='成立', issues=[], options=[], productionNotes=[note])
    rid, _ = env.save_adopt(eid, 'stress', report, 'diagnosis')
    record = dict(
        id='P01',
        owner='asset_design',
        status='applied',
        whereIds=['lobster_platter'],
        reason='原说明',
        reportVersionId=rid,
    )
    base, _ = env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[record]), 'responses')
    return base, report, record


def test_note_only_and_06_correction_leave_worksheet_and_pending_work(episode):
    from test_continuous_wake import run_record
    from test_revision_review import discussion

    env, pid, eid = episode
    wb = env.wb
    base, report, rec = note_setup(env, eid)
    image = env.image(pid, eid, '龙虾盘原图', 'prop')['versionId']
    need = wb._need(eid, 'lobster_platter')
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (need['id'], image))
    wb.set_asset_need(eid, 'lobster_platter', need['revision'], 'reuse', 'select-original', version_id=image)
    wb.set_asset_need(
        eid,
        'lobster_platter',
        wb._need(eid, 'lobster_platter')['revision'],
        'edit_prompt',
        'director-prompt',
        prompt='导演指定的浅盘',
    )
    before = wb.asset_worksheet(eid)
    art = env.art(eid, 'asset_design')
    job = open_job(env, eid, base, 'productionNoteResponses', 'P01', 'edit-note')
    newer, _ = env.save_adopt(eid, 'stress', dict(report, retelling='纠正报告复述'), 'correct-report')
    with env.db() as db:
        wb._record_impacts(
            db,
            dict(project_id=art['project_id'], episode_id=eid),
            [dict(target='workflow:asset_design', reason='上游另一个动作待核')],
            'workflow_change',
            'script:other',
        )

    def write(req):
        data = json.loads(sections(req.prompt)['local_material'])
        assert [a['id'] for a in data['cards']] == ['lobster_platter']
        assert [s['id'] for s in data['scriptScenes']] == ['S01']
        assert 'reportVersionId' not in str(data)
        return draft(
            req,
            productionNoteResponses=json.dumps(
                [dict(rec, reason='盛放盘已落实', evidence=[dict(whereId='lobster_platter', quote='金属盘上的大龙虾')])],
                ensure_ascii=False,
            ),
        )

    env.codex.script = [write]
    env.drain(job['runId'])
    v = version(env, job)
    assert json.loads(v['content'])['productionNoteResponses'][0]['reportVersionId'] == newer
    pending = wb.impacts(eid)
    cid = run_record(env, eid)

    def accept(req):
        data = json.loads(sections(req.prompt)['judgment_materials'])
        assert data['imageIds'] == [image] and len(req.images) == 1
        return discussion(req, action='adopt', reason='仅纠正登记，沿用龙虾盘原图')

    env.codex.script = [accept]
    wb._continuous_adopt(cid, 'asset_design', v['id'])
    assert env.art(eid, 'asset_design')['adopted_version_id'] == v['id']
    assert len([r for r in env.codex.calls if r.purpose!='expert_rule']) == 2 and wb.impacts(eid) == pending
    assert wb.asset_worksheet(eid)['rows'] == before['rows']
    assert any(i['reason'] == '上游另一个动作待核' for i in wb.impacts(eid))


def test_stale_scene_before_adoption(episode):
    env, _, eid = episode
    wb = env.wb
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    job = open_job(env, eid, base, 'assets', 'lobster_platter', 'revise')
    env.codex.script = [edit_card('lobster_platter', '蓝盘')]
    env.drain(job['runId'])
    v = version(env, job)
    script = env.art(eid, 'script')['versions'][-1]['content']
    script['scenes'][0]['action'] = '场内现在改为用靴盒'
    env.save_adopt(eid, 'script', script, 'change-scene')
    with pytest.raises(Conflict, match='依据已变化'):
        wb.adopt(art['id'], v['id'], base, 'stale-adopt')
    assert env.art(eid, 'asset_design')['adopted_version_id'] == base
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.continuous import UserChange

    cid = run_record(env, eid)
    with pytest.raises(UserChange):
        wb._continuous_adopt(cid, 'asset_design', v['id'])
    assert len([r for r in env.codex.calls if r.purpose!='expert_rule']) == 1
    env.codex.script = [
        edit_card('lobster_platter', '场内改用靴盒'),
        lambda req: discussion(req, action='adopt', reason='依据新动作完成修改'),
    ]
    wb._expert_repair_step(cid)
    adopted = env.art(eid, 'asset_design')['adopted_version_id']
    assert wb._continuous_version(adopted)['assets'][0]['description'] == '场内改用靴盒'
    assert len([r for r in env.codex.calls if r.purpose!='expert_rule']) == 3


@pytest.mark.parametrize('before_checkpoint', [False, True])
def test_recover_raw_reply_after_interrupted_save(episode, monkeypatch, before_checkpoint):
    from workbench.service import Workbench

    env, _, eid = episode
    wb = env.wb
    art = env.art(eid, 'asset_design')
    job = open_job(env, eid, art['adopted_version_id'], 'assets', 'lobster_platter', 'interrupted')
    rid = job['runId']
    env.codex.script = [edit_card('lobster_platter', '白瓷盘')]

    def interrupt(*args, **kwargs):
        raise RuntimeError('模拟回包之后写入中断')

    if before_checkpoint:
        from workbench import storage

        real = storage.write_atomic

        def interrupted_checkpoint(path, data):
            if path.name == 'local-reply.json':
                interrupt()
            return real(path, data)

        monkeypatch.setattr(storage, 'write_atomic', interrupted_checkpoint)
    else:
        monkeypatch.setattr(wb, '_ingest', interrupt)
    env.drain(rid)
    monkeypatch.undo()
    (wb.store.run_dir(rid) / 'result.json').write_text('{}')  # a partial old normalized result
    env.wb = Workbench(wb.store.root, wb.executors)
    assert env.wb.retry_run(rid, command_id='resume-original') == {'runId': rid}
    env.drain(rid)
    v = version(env, job)
    env.wb.adopt(art['id'], v['id'], art['adopted_version_id'], 'recovered')
    assert json.loads(v['content'])['assets'][0]['description'] == '白瓷盘'
    assert len(env.codex.calls) == 1


@pytest.mark.parametrize(
    'invalid,error',
    [
        (dict(dependsOn=['tour_bus']), '循环'),
        (dict(dependsOn=['absent']), '不存在'),
        (dict(productCode='absent'), '商品编号'),
    ],
)
def test_invalid_local_card_fails_whole_candidate_gate(episode, invalid, error):
    env, _, eid = episode
    art = env.art(eid, 'asset_design')
    job = open_job(env, eid, art['adopted_version_id'], 'assets', 'tour_bus', 'invalid')

    def bad(req):
        card = next(c for c in art['versions'][-1]['content']['assets'] if c['id'] == 'tour_bus')
        return draft(req, assets=json.dumps([dict(card, **invalid)]))

    env.codex.script = [bad, bad]
    env.drain(job['runId'])
    with env.db() as db:
        assert error in db.execute('SELECT diagnostic FROM run WHERE id=?', (job['runId'],)).fetchone()[0]
        assert not db.execute('SELECT 1 FROM version WHERE source_run_id=?', (job['runId'],)).fetchone()


def test_cross_segment_note_needs_real_quotes_and_all_locations(episode):
    from test_batch1_precision_efficiency import _two_shots

    env, _, eid = episode
    wb = env.wb
    _, _, record = note_setup(env, eid)
    env.save_adopt(
        eid,
        'asset_design',
        dict(
            productionNoteResponses=[
                dict(
                    id='P01',
                    owner='plan',
                    status='assigned',
                    reason='分镜安排',
                    reportVersionId=record['reportVersionId'],
                )
            ]
        ),
        'handoff',
    )
    sids = ['SEG01', 'SEG02']

    # Real batched plan writing; each input scene gets its own batch.
    def batch(req):
        ids = [s['id'] for s in json.loads(sections(req.prompt)['plan_batch'])['segments']]
        return draft(
            req,
            segments=json.dumps([dict(id=s, strategy='flex', purpose='递盘') for s in ids]),
            shots=json.dumps(sum((_two_shots(s, '抬起托盘') for s in ids), [])),
        )

    env.codex.script = [batch, batch]
    job = wb.create_task(eid, 'plan', '分段写', rebuild=True, command_id='plan')
    env.drain(job['runId'])
    plan = json.loads(version(env, job)['content'])
    ids = [next(s['id'] for s in plan['shots'] if s['segment'] == seg) for seg in sids]
    row = dict(
        id='P01',
        owner='plan',
        status='applied',
        reason='两段已拍',
        whereIds=ids,
        reportVersionId=record['reportVersionId'],
    )
    base, _ = env.save_adopt(eid, 'plan', dict(plan, productionNoteResponses=[row]), 'adopt-plan')
    calls = len(env.codex.calls)

    def reply(req, locations, quote):
        data = json.loads(sections(req.prompt)['local_material'])
        if 'segmentFindings' in data:
            assert 'shots' not in data and len(data['segmentFindings']) == 2
        else:
            local_ids = [s['id'] for s in data['shots']]
            assert len(local_ids) == 1 and local_ids[0] in ids
            locations = [i for i in locations if i in local_ids]
        return draft(
            req,
            productionNoteResponses=json.dumps(
                [dict(row, whereIds=locations, evidence=[dict(whereId=i, quote=quote) for i in locations])]
            ),
        )

    for command, locations, quote in [
        ('no-proof', ids, '桌面放着红杯'),
        ('omit-other', ids[:1], '抬起托盘'),
        ('id-only', ids, ids[0]),
    ]:
        bad = open_job(env, eid, base, 'productionNoteResponses', 'P01', command, 'plan', whereIds=ids[:1])
        env.codex.script = [lambda req: reply(req, locations, quote)] * 4
        env.drain(bad['runId'])
        with env.db() as db:
            assert not db.execute('SELECT 1 FROM version WHERE source_run_id=?', (bad['runId'],)).fetchone()
    good = open_job(env, eid, base, 'productionNoteResponses', 'P01', 'both', 'plan', whereIds=ids[:1])
    env.codex.script = [lambda req: reply(req, ids, '抬起托盘')] * 3
    env.drain(good['runId'])
    v = version(env, good)
    assert len(env.codex.calls) - calls == 11
    assert json.loads(v['content'])['shots'] == plan['shots']
    assert wb.adopt(env.art(eid, 'plan')['id'], v['id'], base, 'adopt-both')['impacts'] == []


@pytest.mark.parametrize('includes_target', [True, False])
def test_shot_patch_retry_keeps_read_only_continuity_out_of_the_reply(tmp_path, monkeypatch, includes_target):
    from test_batch1_precision_efficiency import _two_shots

    edit_segment, reference_segment = 'SC06-S02', 'SC06-S03'
    env, _, eid = make_shooting_episode(tmp_path, [
        dict(id=sid, order=i, sceneId='S01', duration_ms=5000, action=action)
        for i, (sid, action) in enumerate([
            (edit_segment, '女主人把地垫铺平'), (reference_segment, 'MILO 抛球，小狗松开响鸭')
        ], 1)
    ])
    wb = env.wb
    env.save_adopt(eid, 'stress', dict(
        retelling='先铺地垫再抛球', scope='本集', diagnosis='需对齐顺序', issues=[], options=[],
        productionNotes=[dict(id='P02', note='铺垫和抛球的动作顺序', sceneIds=['S01'])],
    ), 'incident-reminder')

    def batch(req):
        ids = [row['id'] for row in json.loads(sections(req.prompt)['plan_batch'])['segments']]
        return draft(req, segments=json.dumps([dict(id=sid, strategy='flex', purpose='动作') for sid in ids]),
                     shots=json.dumps([shot for sid in ids for shot in _two_shots(sid, '旧动作')]))

    env.codex.script = [batch, batch]
    first = wb.create_task(eid, 'plan', '分段写', rebuild=True, command_id='first-board')
    env.drain(first['runId'])
    board = json.loads(version(env, first)['content'])
    board['shots'][-2]['action'] = 'MILO 抛球，小狗松开响鸭'
    base, _ = env.save_adopt(eid, 'plan', board, 'base-board')
    edit_shot = next(row['id'] for row in board['shots'] if row['segment'] == edit_segment)
    reference_shot = board['shots'][-2]['id']
    scope = dict(field='shots', id='P02', whereIds=[edit_shot])
    goal = f'移除前一段的抛球，抛球和松鸭动作集中在 {reference_shot}，保持动作衔接'
    job = wb.create_task(eid, 'plan', goal, base_version_id=base, local_edit=scope, command_id='patch-order')

    def inspect(req):
        packet = json.loads(sections(req.prompt)['local_material'])
        assert packet['editScope'] == dict(shots=[edit_shot], segments=[])
        assert [row['id'] for row in packet['shots']] == [edit_shot]
        assert not packet['segments']
        assert [row['id'] for row in packet['readOnly']['segments']] == [edit_segment]
        assert reference_segment in [row['id'] for row in packet['readOnly']['shootingSegments']]
        assert '可写字段：shots\n' in req.prompt
        assert '禁止把参考行放进回包' in req.prompt

    def outside_scope(req):
        inspect(req)
        if req.attempt == 2:
            assert '未收到点名位置的实际修改' in req.prompt
            assert '不要只返回修改说明、notes 或局部补丁' not in req.prompt
        shots = [dict(id=reference_shot, action='过早抛球')]
        if includes_target:
            shots.append(dict(id=edit_shot, action='女主人铺平地垫'))
        return draft(req, shots=json.dumps(shots), segments=json.dumps([dict(id=edit_segment, purpose='不该改段说明')]),
                     notes='越界备注', productionNoteResponses='不是登记格式')

    calls = len(env.codex.calls)
    env.codex.script = [outside_scope, outside_scope]
    env.drain(job['runId'])
    if includes_target:
        assert len(env.codex.calls) == calls + 1
        result = json.loads(version(env, job)['content'])
        assert result == dict(board, shots=[
            dict(row, action='女主人铺平地垫') if row['id'] == edit_shot else row for row in board['shots']
        ])
        return
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?', (job['runId'],)).fetchone()[0] == 'failed'
        assert not db.execute('SELECT 1 FROM version WHERE source_run_id=?', (job['runId'],)).fetchone()

    # A retry saved by the old worker may still contain the generic all-fields instruction.
    old_prompt = wb._format_repair_prompt
    with monkeypatch.context() as patch:
        patch.setattr(wb, '_format_repair_prompt', lambda *args, **kw: old_prompt(*args))
        retry = wb.retry_run(job['runId'], command_id='test:format-switch:legacy')

    def corrected(req):
        inspect(req)
        assert '无需回交只读段、未修改的行或整段原稿' in req.prompt
        assert '不要只返回修改说明、notes 或局部补丁' not in req.prompt
        return draft(req, shots=json.dumps([dict(id=edit_shot, action='女主人铺平地垫')]))

    env.codex.script = [corrected]
    env.drain(retry['runId'])
    result = json.loads(version(env, retry)['content'])
    assert result['segments'] == board['segments']
    assert result['shots'] == [
        dict(row, action='女主人铺平地垫') if row['id'] == edit_shot else row for row in board['shots']
    ]


def test_plan_reminder_forwarded_to_prompts_inherits_expert_edition(episode):
    env, _, eid = episode
    report, _ = env.save_adopt(eid, 'stress', dict(retelling='递盘', scope='本集', diagnosis='成立',
        issues=[], options=[], productionNotes=[dict(id='P01', note='确认声音', sceneIds=['S01'])]), 'sound-note')
    plan = env.plan86({'G01': [5000]})
    base, _ = env.save_adopt(eid, 'plan', plan, 'before-sound-note')
    expected = dict(id='P01', status='reassign', owner='prompts', whereIds=[], reason='提示词负责写明声音')
    calls = len(env.codex.calls)
    job = open_job(env, eid, base, 'productionNoteResponses', 'P01', 'forward-sound', 'plan', expectedResponse=expected)
    env.drain(job['runId'])
    saved = version(env, job)
    assert len(env.codex.calls) == calls
    assert json.loads(saved['content']) == dict(env.wb._continuous_version(base),
        productionNoteResponses=[dict(expected, evidence=[], reportVersionId=report)])
    with env.db() as db:
        items = [db.execute('SELECT number FROM expert_rule_item WHERE ref=?', (ref,)).fetchone()[0]
                 for ref in (base, saved['id'])]
        assert items[0] == items[1]


def test_expert_orders_single_card_and_adopts_specific_candidate(episode):
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.continuous import UserChange

    env, _, eid = episode
    wb = env.wb
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    cid = run_record(env, eid)
    calls = []

    def respond(req):
        m = wb.run_manifest(req.run_id)['manifest']
        calls.append((m.get('judgmentKind'), bool(m.get('localEdit'))))
        if m.get('localEdit'):
            return edit_card('tour_bus', '黄色大巴')(req)
        if len(calls) == 1:
            return discussion(
                req, action='revise', reason='把大巴改为黄色', localEdit=dict(field='assets', id='tour_bus')
            )
        data = json.loads(sections(req.prompt)['judgment_materials'])
        assert [c['id'] for c in data['current']['cards']] == ['tour_bus']
        return discussion(req, action='adopt', reason='大巴已改为黄色')

    env.codex.script = [respond] * 3
    with pytest.raises(UserChange):
        wb._stage_ruling(
            cid, 'asset_design', next(v for v in art['versions'] if v['id'] == base), wb.adoption_gate(base)
        )
    wb._expert_repair_step(cid)
    assert calls == [('采用决定', False), (None, True), ('采用决定', False)]
    adopted = env.art(eid, 'asset_design')['adopted_version_id']
    assert wb._continuous_version(adopted)['assets'][1]['description'] == '黄色大巴'


def test_final_writer_inputs_same_base_same_result(episode):
    env, _, eid = episode
    wb = env.wb
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    cards = [dict(a) for a in wb._continuous_version(base)['assets']]
    cards[0]['description'] = '白瓷盘盛龙虾'
    job = wb.create_task(eid, 'asset_design', '局部修订', base_version_id=base, command_id='full')
    env.codex.scope_verdict = lambda req: {'scope':json.dumps({'assets':['lobster_platter']})}
    env.codex.script = [lambda req: draft(req, assets=json.dumps(cards, ensure_ascii=False))]
    env.drain(job['runId'])
    full = version(env, job)
    local = open_job(env, eid, base, 'assets', 'lobster_platter', 'limited')
    env.codex.script = [edit_card('lobster_platter', '白瓷盘盛龙虾')]
    env.drain(local['runId'])
    assert json.loads(full['content']) == json.loads(version(env, local)['content'])
    locator,writer,targeted=[request for request in env.codex.calls if request.purpose!='expert_rule']
    assert locator.purpose=='manuscript_scope' and 'tour_bus' not in sections(writer.prompt)['local_material']
    assert targeted.purpose=='revise'


def test_key_visual_limit_across_unchanged_cards(episode):
    env, _, eid = episode
    cards = [
        dict(
            id=f'scene{i}', kind='scene', title=f'地点{i}', description='真实场景', imagePrompt='远景', keyVisual=i <= 3
        )
        for i in range(1, 5)
    ]
    base, _ = env.save_adopt(eid, 'asset_design', dict(assets=cards), 'three-visuals')
    job = open_job(env, eid, base, 'assets', 'scene4', 'fourth')
    env.codex.script = [lambda req: draft(req, assets=json.dumps([dict(cards[3], keyVisual=True)]))] * 2
    env.drain(job['runId'])
    with env.db() as db:
        assert (
            '关键视觉每集最多三项' in db.execute('SELECT diagnostic FROM run WHERE id=?', (job['runId'],)).fetchone()[0]
        )
        assert not db.execute('SELECT 1 FROM version WHERE source_run_id=?', (job['runId'],)).fetchone()


def test_dependency_selects_only_existing_affected_images(episode):
    from test_revision_review import discussion
    from test_continuous_wake import run_record
    from workbench.continuous import Halt

    env, pid, eid = episode
    wb = env.wb
    art = env.art(eid, 'asset_design')
    cards = wb._continuous_version(art['adopted_version_id'])['assets']
    cards.append(dict(cards[0], id='served_dish', dependsOn=['lobster_platter']))
    base, _ = env.save_adopt(eid, 'asset_design', dict(assets=cards), 'dependent')
    for card in cards:
        key = card['id']
        vid = env.image(pid, eid, key, 'scene' if card['kind'] == 'scene' else 'prop')['versionId']
        need = wb._need(eid, key)
        with env.db() as db:
            db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (need['id'], vid))
        wb.set_asset_need(eid, key, need['revision'], 'reuse', 'reuse-' + key, version_id=vid)
        wb.set_asset_need(
            eid, key, wb._need(eid, key)['revision'], 'edit_prompt', 'custom-' + key, prompt='导演手调' + key
        )
    before = wb.asset_worksheet(eid)['rows']
    job = open_job(env, eid, base, 'assets', 'lobster_platter', 'plate-change')
    env.codex.script = [edit_card('lobster_platter', '餐盘加浅边')]
    env.drain(job['runId'])
    impacts = wb.adopt(art['id'], version(env, job)['id'], base, 'adopt-change')['impacts']
    assert {i['target'] for i in impacts} == {
        'asset_design:asset:lobster_platter',
        'asset_design:asset:served_dish',
    }
    after = wb.asset_worksheet(eid)['rows']
    assert after[1:] == before[1:]
    assert [(r['adopted_version_id'], r['image_prompt']) for r in before] == [
        (r['adopted_version_id'], r['image_prompt']) for r in after
    ]
    cid = run_record(env, eid, state='paused')

    def check(req):
        data = json.loads(sections(req.prompt)['judgment_materials'])
        assert data['imageIds']
        return discussion(req, needsRevision=False, reason='原图中浅盘边缘与设计相符')

    env.codex.script = [check, check]

    def process(i):
        return wb._continuous_delivery_problem(
            cid, dict(stage='asset_design', localImpact=i['id'], problem=i['reason'])
        )

    with pytest.raises(Halt):
        process(impacts[0])
    assert len(env.codex.calls) == 1
    wb._continuous_update(cid, state='running')
    for i in impacts:
        assert process(i)
        assert process(i)
    assert len(env.codex.calls) == 3
    assert wb.asset_worksheet(eid)['rows'] == after


@pytest.mark.parametrize('wrong_image', [False, True])
def test_handoff_enters_08_expert_acceptance_with_existing_first_review(episode, wrong_image):
    from test_continuous_wake import run_record
    from test_revision_review import discussion

    env, _, eid = episode
    wb = env.wb
    base, _, row = note_setup(env, eid)
    plan = env.plan86({'G01': [5000], 'G02': [5000], 'G03': [5000]})
    for i, s in enumerate(plan['shots']):
        s.update(
            action=['提起龙虾盘', '放稳龙虾盘', '乘车离开'][i],
            visibleRoles=[],
            propStates={},
            origin=dict(scene='S01' if i < 2 else 'S02', line='动作正文'),
        )
    image = env.image(env.art(eid, 'asset_design')['project_id'], eid, '餐盘参考', 'prop')['versionId']
    wb.mark_image(eid, image, 'required', [s['id'] for s in plan['shots']], command_id='bind-before-review')
    if wrong_image:
        wrong = env.image(env.art(eid, 'asset_design')['project_id'], eid, '错绑的空盘', 'prop', rgb=(40, 20, 10))[
            'versionId'
        ]
        plan['shots'][0]['startAssetId'] = wrong
    plan_vid, _ = env.save_adopt(eid, 'plan', plan, 'plan-before-transfer')
    if not wb.adoption_gate(plan_vid)['review']:
        env.drain(wb.submit_review(plan_vid, 'first-review')['runId'])
    first = wb.adoption_gate(plan_vid)['review']['id']
    job = open_job(env, eid, base, 'productionNoteResponses', 'P01', 'delegate')
    env.codex.script = [
        lambda req: draft(
            req,
            productionNoteResponses=json.dumps(
                [dict(id='P01', status='assigned', owner='plan', reason='分镜确认餐盘动作')]
            ),
        )
    ]
    env.drain(job['runId'])
    transfer = wb.adopt(env.art(eid, 'asset_design')['id'], version(env, job)['id'], base, 'handoff')
    (impact,) = transfer['impacts']
    assert impact['target'] == 'plan:note:P01'
    cid = run_record(env, eid)
    kinds = []

    def answer(req):
        h = wb.run_manifest(req.run_id)['manifest']
        kind = h.get('judgmentKind')
        kinds.append(kind or '写稿')
        if kind == '分镜分场核对':
            packet=json.loads(sections(req.prompt)['judgment_materials'])
            shots=packet.get('shots',[])
            return discussion(req,finding='本场原句与龙虾盘用途已核实',
                              evidence=[dict(whereId=s['id'],quote=s['action']) for s in shots])
        if kind == '单条制作提醒核对':
            data = json.loads(sections(req.prompt)['judgment_materials'])
            assert [r['owner'] for r in data['assignments']] == ['plan']
            assert [s['id'] for s in data['segments']] == ['G01', 'G02']
            return discussion(
                req,
                mode='reference' if wrong_image and '提醒引用核对' not in kinds else 'record',
                whereIds=['S01', 'S02'],
                reason='核实两镜龙虾盘的实际用途',
                evidence=[dict(whereId=s['id'], quote=s['action']) for s in plan['shots'][:2]],
                response=dict(id='P01', owner='plan', status='applied', whereIds=['S01', 'S02'], reason='两镜可见'),
            )
        if kind == '提醒引用核对':
            data = json.loads(sections(req.prompt)['judgment_materials'])
            if data['shots'][0]['id'] != 'S01':
                return discussion(req,action='adopt',reason='本段已有引用可用')
            assert set(data['imageIds']) == {wrong, image}
            old = next(i['key'] for i in data['candidates'] if i['name'] == '错绑的空盘')
            return discussion(
                req,
                action='revise',
                manuscriptChange=False,
                reason='第一镜移除空盘图，保留有龙虾的采用图',
                referenceOps=[
                    dict(action='remove', shots=['S01'], **{'from': old}, purpose='餐盘', reason='空盘与镜内用途不符')
                ],
            )
        if h.get('localEdit'):
            return draft(
                req,
                productionNoteResponses=json.dumps(
                    [
                        dict(
                            id='P01',
                            owner='plan',
                            status='applied',
                            whereIds=['S01', 'S02'],
                            reason='两镜可见',
                            evidence=[dict(whereId=s['id'], quote=s['action']) for s in plan['shots'][:2]],
                        )
                    ]
                ),
            )
        if kind == '返修验收':
            return discussion(req, action='adopt', reason='两镜原文和登记一致')
        raise AssertionError(kind)

    env.codex.script = [answer] * 18
    assert wb._continuous_delivery_problem(
        cid, dict(stage='plan', problem=impact['reason'], localImpact=impact['id'])
    )
    revised = env.art(eid, 'plan')['adopted_version_id']
    assert revised != plan_vid
    accepted = wb.adoption_gate(revised)['revisionAcceptance']
    assert accepted['firstReviewId'] == first
    assert accepted['checked'] == ['G01', 'G02'] and accepted['inherited'] == ['G03']
    assert wb._continuous_version(revised)['shots'] == plan['shots']
    assert kinds[0] == '单条制作提醒核对'
    assert kinds[-1] == '返修验收'
    assert '写稿' not in kinds
    with env.db() as db:
        numbers=[db.execute('SELECT number FROM expert_rule_item WHERE ref=?',(v,)).fetchone() for v in (plan_vid,revised)]
        if all(numbers):
            assert numbers[0][0]==numbers[1][0]
    if wrong_image:
        with env.db() as db:
            assert wrong not in wb._plan_review_refs(db, eid, wb._continuous_version(revised))
            bindings = db.execute(
                """SELECT detail FROM ai_decision WHERE episode_id=? AND stage='plan'
                   AND json_extract(detail,'$.recordKind')='reference_edit'""", (eid,)).fetchall()
            assert [json.loads(r[0])['execution']['shots'] for r in bindings] == [['S01']]
            checks = db.execute(
                """SELECT detail FROM ai_decision WHERE ref=? AND reverted_at IS NULL
                   AND json_extract(detail,'$.acceptance.bindingExecution') IS NOT NULL""", (plan_vid,)).fetchall()
            assert checks and all(json.loads(r[0])['acceptance']['checked'] == ['G01'] for r in checks)
    assert impact['id'] not in {i['id'] for i in wb.impacts(eid)}
    calls = len(env.codex.calls)
    assert wb._continuous_delivery_problem(cid, dict(stage='plan', problem=impact['reason'], localImpact=impact['id']))
    assert len(env.codex.calls) == calls



@pytest.mark.parametrize('stage', ['asset_design', 'plan'])
def test_final_inputs_for_same_note(episode, stage):
    env, _, eid = episode
    wb = env.wb
    base, _, row = note_setup(env, eid)
    where = ['lobster_platter']
    quotes = ['金属盘上的大龙虾']
    if stage == 'plan':
        env.save_adopt(
            eid,
            'asset_design',
            dict(
                productionNoteResponses=[
                    dict(
                        id='P01',
                        owner='plan',
                        status='assigned',
                        reason='分镜核对两处动作',
                        reportVersionId=row['reportVersionId'],
                    )
                ]
            ),
            'plan-owned',
        )
        plan = env.plan86({'G01': [5000], 'G02': [5000]})
        where = ['S01', 'S02']
        quotes = ['提起龙虾盘', '放稳龙虾盘']
        for s, quote in zip(plan['shots'], quotes):
            s.update(action=quote, visibleRoles=[], propStates={}, origin=dict(scene='S01', line='递盘'))
        row = dict(row, owner='plan', whereIds=where)
        base, _ = env.save_adopt(eid, 'plan', dict(plan, productionNoteResponses=[row]), 'plan-with-note')
    patch = dict(row, reason='核实落点', evidence=[dict(whereId=k, quote=q) for k, q in zip(where, quotes)])
    patch.pop('reportVersionId')

    def respond(req):
        data = json.loads(sections(req.prompt)['local_material'])
        if stage == 'plan' and 'segmentFindings' not in data:
            local = {s['id'] for s in data['shots']}
            evidence = [r for r in patch['evidence'] if r['whereId'] in local]
            assert len(evidence) == 1
            return draft(req, productionNoteResponses=json.dumps([dict(reason='核实落点', evidence=evidence)], ensure_ascii=False))
        return draft(req, productionNoteResponses=json.dumps([patch], ensure_ascii=False))

    calls = len(env.codex.calls)
    local = open_job(env, eid, base, 'productionNoteResponses', 'P01', 'limited-note', stage, whereIds=where)
    env.codex.script = [respond] * (3 if stage == 'plan' else 1)
    env.drain(local['runId'])
    amended=json.loads(version(env, local)['content'])
    original=wb._continuous_version(base)
    assert {k:v for k,v in amended.items() if k!='productionNoteResponses'}=={k:v for k,v in original.items() if k!='productionNoteResponses'}
    assert amended['productionNoteResponses'][0]['reason']==patch['reason']
    writers = env.codex.calls[calls:]
    assert len(writers) == (3 if stage == 'plan' else 1)
    assert all(not w.images and 'local_material' in sections(w.prompt) for w in writers)
    if stage == 'plan':
        summary = json.loads(sections(writers[-1].prompt)['local_material'])
        assert len(summary['segmentFindings']) == 2 and 'shots' not in summary


def test_source_changes_while_model_is_running(episode):
    env, _, eid = episode
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    job = open_job(env, eid, base, 'assets', 'lobster_platter', 'late-reply')

    def late(req):
        script = env.wb._continuous_version(env.art(eid, 'script')['adopted_version_id'])
        script['scenes'][0]['action'] = '改用玻璃碗'
        env.save_adopt(eid, 'script', script, 'replace-source-during-request')
        return edit_card('lobster_platter', '旧稿写的灰盘')(req)

    env.codex.script = [late]
    env.drain(job['runId'])
    with env.db() as db:
        assert db.execute('SELECT reason FROM run WHERE id=?', (job['runId'],)).fetchone()[0] == '局部修订依据已变化'
        assert not db.execute('SELECT id FROM version WHERE source_run_id=?', (job['runId'],)).fetchone()
    assert len(env.codex.calls) == 1 and env.art(eid, 'asset_design')['adopted_version_id'] == base


def test_product_card_freezes_selected_original_and_role_evidence(tmp_path):
    from test_asset_worksheet import prepare
    from PIL import Image
    from io import BytesIO

    env, eid, identity, cards = prepare(tmp_path)
    wb = env.wb
    art = env.art(eid, 'asset_design')
    catalog = wb.project_resources(art['project_id'], eid)['products']
    product = catalog[0]
    selected = dict(
        id='pack',
        kind='prop',
        roleId='milo',
        title='商品',
        description='使用目录原图',
        imagePrompt='',
        evidenceStatus='verified',
        productCode=product['code'],
        dependsOn=['milo'],
    )
    base, _ = env.save_adopt(eid, 'asset_design', dict(assets=[*cards, selected]), 'product-card')
    job = open_job(env, eid, base, 'assets', 'pack', 'repair-product')

    def write(req):
        data = json.loads(sections(req.prompt)['local_material'])
        assert [p['code'] for p in data['products']] == [product['code']]
        assert {c['id'] for c in data['cards']} == {'pack', 'milo'}
        assert data['standards'] and identity in data['imageIds']
        original = wb.project_product_image(art['project_id'], product['code'], eid)
        with Image.open(BytesIO(original)) as source:
            for path in req.images:
                with Image.open(path) as image:
                    if (
                        image.size == source.size
                        and image.convert('RGBA').tobytes() == source.convert('RGBA').tobytes()
                    ):
                        break
            else:
                pytest.fail('模型未收到所选商品原图像素')
        return draft(req, assets=json.dumps([dict(selected, description='保留商品原图上的图案')], ensure_ascii=False))

    env.codex.script = [write]
    env.drain(job['runId'])
    assert json.loads(version(env, job)['content'])['assets'][:-1] == cards


def test_replace_one_image_reviews_new_picture_and_leaves_unrelated_need_pending(episode):
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.executors.fake import directed

    env, pid, eid = episode
    wb = env.wb
    key = 'lobster_platter'
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    old = env.image(pid, eid, '原餐盘', 'prop')['versionId']
    need = wb._need(eid, key)
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (need['id'], old))
    wb.set_asset_need(eid, key, need['revision'], 'reuse', 'old-choice', version_id=old)
    other = wb._need(eid, 'tour_bus')
    job = open_job(env, eid, base, 'assets', key, 'new-plate')
    env.codex.script = [edit_card(key, '宽边龙虾盘')]
    env.drain(job['runId'])
    (impact,) = wb.adopt(art['id'], version(env, job)['id'], base, 'adopt-plate')['impacts']
    cid = run_record(env, eid)

    def answer(req):
        kind = wb.run_manifest(req.run_id)['manifest'].get('judgmentKind')
        if kind == '局部采用后的核对':
            return discussion(req, needsRevision=True, reason='原图是窄边，当前要求宽边')
        if kind == 'image_prompt_revision':
            return discussion(req, prompt='宽边餐盘上放着一只龙虾')
        return directed(req, 'codex')

    env.codex.script = [answer] * 8
    assert wb._continuous_delivery_problem(
        cid, dict(stage='asset_design', problem=impact['reason'], localImpact=impact['id'])
    )
    new = wb._need(eid, key)['adopted_version_id']
    assert new and new != old and wb._need(eid, 'tour_bus') == other
    reviews = wb.image_assessments(eid)
    assert any(r['version_id'] == new and r['body']['recordKind'] == 'independent_review' for r in reviews)
    assert (
        len([r for r in env.codex.calls if r.purpose!='expert_rule' and wb.run_manifest(r.run_id)['manifest'].get('judgmentKind') == '选图决定'])
        == 1
    )


def _opaque_gradient_png(size=(1200, 800)) -> bytes:
    from io import BytesIO
    from PIL import Image

    im = Image.linear_gradient('L').resize(size).convert('RGB')
    out = BytesIO()
    im.save(out, format='PNG', compress_level=0)
    return out.getvalue()


def test_note_only_writer_sends_no_images_and_assigned_omits_unrelated_cards(episode):
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench import localrevision

    env, pid, eid = episode
    wb = env.wb
    raw_png = _opaque_gradient_png((640, 480))
    for key, label in (('lobster_platter', '龙虾盘高清图'), ('tour_bus', '大巴高清图')):
        vid_img = wb.register_asset(pid, label, raw_png, 'prop', episode_id=eid)['versionId']
        need = wb._need(eid, key)
        with env.db() as db:
            db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (need['id'], vid_img))
        wb.set_asset_need(eid, key, need['revision'], 'reuse', 'bind-' + key, version_id=vid_img)
    platter_img = wb._need(eid, 'lobster_platter')['adopted_version_id']

    report = dict(
        retelling='复述',
        scope='本集',
        diagnosis='成立',
        issues=[],
        options=[],
        productionNotes=[dict(id='P01', note='龙虾盘需在分镜确认使用', sceneIds=['S01', 'S02'])],
    )
    rid, _ = env.save_adopt(eid, 'stress', report, 'stress-p01')

    # 1) 07 assigned note with no whereIds: writer receives 0 images AND no fallback card imageIds/observations.
    assigned_rec = dict(id='P01', owner='plan', status='assigned', reason='交由08确认', reportVersionId=rid)
    base_assigned, _ = env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[assigned_rec]), 'assigned-07')
    job_assigned = open_job(env, eid, base_assigned, 'productionNoteResponses', 'P01', 'edit-assigned-07')

    def write_assigned(req):
        data = json.loads(sections(req.prompt)['local_material'])
        assert req.images == []
        assert data['imageIds'] == [] and data['observations'] == []
        assert 'catalogImageCodes' not in data
        return draft(req, productionNoteResponses=json.dumps([dict(assigned_rec, reason='08核对S01龙虾盘')], ensure_ascii=False))

    env.codex.script = [write_assigned]
    env.drain(job_assigned['runId'])
    v_assigned = version(env, job_assigned)['id']
    wb.adopt(env.art(eid, 'asset_design')['id'], v_assigned, base_assigned, 'adopt-assigned-07')

    # 2) 07 applied note with explicit whereIds: writer STILL gets 0 images, while expert ruling sees JPEG copy.
    applied_rec = dict(id='P01', owner='asset_design', status='applied', whereIds=['lobster_platter'], reason='已落实', reportVersionId=rid)
    base_applied, _ = env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=[applied_rec]), 'applied-07')
    job_applied = open_job(env, eid, base_applied, 'productionNoteResponses', 'P01', 'edit-applied-07')

    def write_applied(req):
        data = json.loads(sections(req.prompt)['local_material'])
        assert req.images == []
        assert data['imageIds'] == [platter_img]
        assert '不附带原图' in req.prompt
        return draft(
            req,
            productionNoteResponses=json.dumps(
                [dict(applied_rec, reason='核实金属盘', evidence=[dict(whereId='lobster_platter', quote='金属盘上的大龙虾')])],
                ensure_ascii=False,
            ),
        )

    env.codex.script = [write_applied]
    env.drain(job_applied['runId'])
    v_applied = version(env, job_applied)['id']
    cid = run_record(env, eid)
    expert_calls = []

    def accept_07(req):
        expert_calls.append(req)
        assert len(req.images) == 1 and req.images[0].suffix == '.jpg'
        assert req.images[0].stat().st_size < len(raw_png)
        return discussion(req, action='adopt', reason='已核对登记与原图观察一致')

    env.codex.script = [accept_07]
    wb._continuous_adopt(cid, 'asset_design', v_applied)
    assert len(expert_calls) == 1

    # 3) 08 plan applied note: writer receives 0 images & text note, while 返修验收 receives JPEG transport copy.
    wb._continuous_update(cid, state='done')
    env.save_adopt(
        eid, 'asset_design', dict(productionNoteResponses=[dict(id='P01', owner='plan', status='assigned', reason='分镜落实', reportVersionId=rid)]), 'handoff-08'
    )
    plan = env.plan86({'G01': [5000], 'G02': [5000]})
    plan['shots'][0].update(action='抬起龙虾盘', visibleRoles=[], propStates={}, origin=dict(scene='S01', line='动作'))
    plan['shots'][1].update(action='上车离开', visibleRoles=[], propStates={}, origin=dict(scene='S02', line='动作'))
    wb.mark_image(eid, platter_img, 'required', ['S01', 'S02'], requirement=dict(reason='龙虾盘'), command_id='mark-s01')
    p_row = dict(id='P01', owner='plan', status='applied', whereIds=['S01'], reason='第1镜', reportVersionId=rid)
    p_base, _ = env.save_adopt(eid, 'plan', dict(plan, productionNoteResponses=[p_row]), 'plan-note-base')
    if not wb.adoption_gate(p_base)['review']:
        env.drain(wb.submit_review(p_base, 'first-rv-08')['runId'])
    cid_plan = run_record(env, eid)

    def write_plan_note(req):
        data = json.loads(sections(req.prompt)['local_material'])
        assert req.images == []
        assert data['imageIds'] == [platter_img]
        assert '不附带原图' in req.prompt
        return draft(
            req,
            productionNoteResponses=json.dumps(
                [dict(p_row, reason='第1镜动作已核', evidence=[dict(whereId='S01', quote='抬起龙虾盘')])],
                ensure_ascii=False,
            ),
        )

    env.codex.script = [write_plan_note]
    v_p = localrevision.ordered_revision(
        wb,
        cid_plan,
        eid,
        'plan',
        p_base,
        '核对第1镜提醒登记',
        ['G01'],
        dict(field='productionNoteResponses', id='P01', whereIds=['S01']),
        'test-08-note',
    )

    def accept_08(req):
        assert len(req.images) == 1 and req.images[0].suffix == '.jpg'
        assert req.images[0].stat().st_size < len(raw_png)
        return discussion(req, action='adopt', reason='引文与绑定图一致')

    env.codex.script = [accept_08]
    wb._continuous_adopt(cid_plan, 'plan', v_p)
    assert env.art(eid, 'plan')['adopted_version_id'] == v_p


def test_local_card_compresses_attached_png_and_keeps_catalog_original(episode, tmp_path, monkeypatch):
    from io import BytesIO
    from PIL import Image
    from workbench.storage import sha256_bytes

    env, pid, eid = episode
    wb = env.wb
    large_png = _opaque_gradient_png((1200, 800))
    vid_img = wb.register_asset(pid, '高清龙虾盘', large_png, 'prop', episode_id=eid)['versionId']
    need = wb._need(eid, 'lobster_platter')
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (need['id'], vid_img))
    wb.set_asset_need(eid, 'lobster_platter', need['revision'], 'reuse', 'bind-large', version_id=vid_img)

    # Synthetic product catalog image in tmp_path (no external directory needed).
    prod_img = Image.new('RGBA', (64, 64), (10, 80, 200, 180))
    prod_buf = BytesIO()
    prod_img.save(prod_buf, format='PNG')
    prod_bytes = prod_buf.getvalue()
    (tmp_path / 'pack.png').write_bytes(prod_bytes)
    product = dict(code='P_LOCAL', name='测试商品包', path='pack.png', sha256=sha256_bytes(prod_bytes))
    monkeypatch.setattr(wb, '_project_resources', lambda *a: (tmp_path, dict(products=[product], sections=[])))

    art = env.art(eid, 'asset_design')
    cards = wb._continuous_version(art['adopted_version_id'])['assets']
    pack_card = dict(
        id='pack_card',
        kind='prop',
        title='测试商品卡',
        description='商品包',
        imagePrompt='',
        evidenceStatus='verified',
        productCode='P_LOCAL',
        dependsOn=['lobster_platter'],
    )
    base, _ = env.save_adopt(eid, 'asset_design', dict(assets=[*cards, pack_card]), 'with-pack-card')
    job = open_job(env, eid, base, 'assets', 'pack_card', 'edit-pack-card')

    def check_images(req):
        by_suffix = {p.suffix: p for p in req.images}
        assert '.jpg' in by_suffix and '.png' in by_suffix
        jpg_path, png_path = by_suffix['.jpg'], by_suffix['.png']
        assert jpg_path.name in req.prompt
        assert jpg_path.stat().st_size < len(large_png)
        with Image.open(jpg_path) as im_jpg:
            assert im_jpg.size == (1200, 800)
        with Image.open(png_path) as im_png:
            assert im_png.size == (64, 64)
            assert im_png.convert('RGBA').tobytes() == prod_img.tobytes()
        manifest = wb.run_manifest(req.run_id)['manifest']
        assert any(e.get('role') == 'catalog_image' and e.get('binary') for e in manifest['inputs'])
        assert any(e.get('sha256') == sha256_bytes(large_png) and e['name'].endswith('.png') for e in manifest['inputs'])
        return draft(req, assets=json.dumps([dict(pack_card, description='保留测试商品外观')], ensure_ascii=False))

    env.codex.script = [check_images]
    env.drain(job['runId'])
    assert json.loads(version(env, job)['content'])['assets'][-1]['description'] == '保留测试商品外观'


@pytest.mark.parametrize("wrong_scene", [False, True])
def test_expert_direct_plan_note_local_edit_omits_shot_writing_boilerplate(episode, wrong_scene):
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.continuous import UserChange

    env, pid, eid = episode
    wb = env.wb
    report = dict(
        retelling='复述', scope='本集', diagnosis='成立', issues=[], options=[],
        productionNotes=[dict(id='P01', note='龙虾盘入镜动作', sceneIds=['S01'])],
    )
    rid, _ = env.save_adopt(eid, 'stress', report, 'stress-p01-plan')
    ref_img = env.image(pid, eid, '龙虾盘参照', 'prop')['versionId']
    plan = env.plan86({'G01': [5000], 'G02': [5000]})
    plan['shots'][0].update(action='抬起龙虾盘', visibleRoles=[], propStates={}, origin=dict(scene='S01', line='动作'))
    plan['shots'][1].update(action='上车离开', visibleRoles=[], propStates={}, origin=dict(scene='S02', line='动作'))
    wb.mark_image(eid, ref_img, 'required', ['S01', 'S02'], requirement=dict(reason='参考'), command_id='mark-p01-ref')
    p_row = dict(id='P01', owner='plan', status='applied', whereIds=['S01'], reason='需核实引文', reportVersionId=rid)
    pvid, _ = env.save_adopt(eid, 'plan', dict(plan, productionNoteResponses=[p_row]), 'plan-with-p01')
    env.drain(wb.submit_review(pvid, 'rv-p01')['runId'])
    cid = run_record(env, eid)
    prompts_seen = []
    scenes = []

    def respond(req):
        m = wb.run_manifest(req.run_id)['manifest']
        prompts_seen.append((m.get('judgmentKind'), bool(m.get('localEdit')), req.prompt))
        if m.get('localEdit'):
            assert 'visibleRoles' not in sections(req.prompt)['request'] and 'gridPrompt' not in sections(req.prompt)['request']
            return draft(
                req,
                productionNoteResponses=json.dumps(
                    [dict(p_row, reason='核实S01动作', evidence=[dict(whereId='S01', quote='抬起龙虾盘')])],
                    ensure_ascii=False,
                ),
            )
        if m.get('judgmentKind') == '采用决定':
            packet = json.loads(sections(req.prompt)['judgment_materials'])
            scene = packet['reviewScene']
            scenes.append(scene)
            assert scene in ('S01', 'S02')
            if scene == 'S02':
                assert '抬起龙虾盘' not in json.dumps(packet, ensure_ascii=False)
                if not wrong_scene:
                    return discussion(req, action='adopt', reason='上车离开的镜头成立')
            else:
                assert '上车离开' not in json.dumps(packet, ensure_ascii=False)
            return discussion(
                req,
                action='revise',
                reason='只修 P01 制作提醒登记',
                localEdit=dict(field='productionNoteResponses', id='P01', whereIds=['S01'],
                               expectedResponse=dict(id='P01', owner='plan', status='applied', whereIds=['S01'], reason='核实S01动作')),
            )
        if m.get('judgmentKind') == '返修验收':
            return discussion(req, action='adopt', reason='登记与原镜一致')
        raise AssertionError(m)

    env.codex.script = [respond] * 6
    art = env.art(eid, 'plan')
    if wrong_scene:
        from workbench.continuous import Halt
        with pytest.raises(Halt):
            wb._stage_ruling(cid, 'plan', next(v for v in art['versions'] if v['id'] == pvid), wb.adoption_gate(pvid))
        run = wb._continuous_record(cid)
        assert run['state'] == 'waiting_external' and '登记修改须使用本场实际落点' in run['reason']
        assert scenes.count('S01') == 1 and scenes.count('S02') > 1
        assert env.art(eid, 'plan')['adopted_version_id'] == pvid
        assert all(k=='采用决定' and not local for k,local,_ in prompts_seen)
        return
    with pytest.raises(UserChange):
        wb._stage_ruling(cid, 'plan', next(v for v in art['versions'] if v['id'] == pvid), wb.adoption_gate(pvid))
    wb._expert_repair_step(cid)
    assert sorted(scenes) == ['S01', 'S02']
    assert [(k, l) for k, l, _ in prompts_seen] == [('采用决定', False)] * 2
    wb._expert_repair_step(cid)
    assert len(prompts_seen) == 2
    saved = wb._continuous_version(env.art(eid,'plan')['adopted_version_id'])
    assert saved['shots'] == plan['shots'] and saved['productionNoteResponses'][0]['reason'] == '核实S01动作'


def test_recover_fenced_json_raw_reply_after_interrupted_save(episode, monkeypatch):
    from workbench.service import Workbench

    env, _, eid = episode
    wb = env.wb
    art = env.art(eid, 'asset_design')
    base = art['adopted_version_id']
    job = open_job(env, eid, base, 'assets', 'lobster_platter', 'interrupted-fenced')
    rid = job['runId']
    fenced_holder = []

    def fenced_reply(req):
        data = json.loads(sections(req.prompt)['local_material'])
        card = next(a for a in data['cards'] if a['id'] == 'lobster_platter')
        payload = draft(req, assets=json.dumps([dict(card, description='青花瓷盘')], ensure_ascii=False))
        fenced_holder.append(payload)
        return payload

    def interrupt(*args, **kwargs):
        raise RuntimeError('模拟保存时断电')

    env.codex.script = [fenced_reply]
    monkeypatch.setattr(wb, '_ingest', interrupt)
    env.drain(rid)
    monkeypatch.undo()

    run_dir = wb.store.run_dir(rid)
    (run_dir / 'local-reply.json').unlink(missing_ok=True)
    (run_dir / 'result.json').unlink(missing_ok=True)
    (run_dir / 'raw-response-1.txt').write_text(
        '已完成单卡修改：\n```json\n' + json.dumps(fenced_holder[0], ensure_ascii=False) + '\n```\n',
        encoding='utf-8',
    )
    env.wb = Workbench(wb.store.root, wb.executors)
    assert env.wb.retry_run(rid, command_id='resume-fenced-original') == {'runId': rid}
    env.drain(rid)
    v = version(env, job)
    assert json.loads(v['content'])['assets'][0]['description'] == '青花瓷盘'
    assert len(env.codex.calls) == 1


@pytest.mark.parametrize('missing_quote',[False,True])
def test_e35_frozen_registration_orders_leave_other_scene_and_resume_alone(episode,missing_quote):
    from test_continuous_wake import run_record
    env,_,eid=episode
    wb=env.wb
    _,report,_=note_setup(env,eid)
    notes=[dict(id=k,note='查看餐盘动作',sceneIds=['S01']) for k in ('P01','P02')]
    report_id,_=env.save_adopt(eid,'stress',dict(report,productionNotes=notes),'r35')
    assignments=[dict(id=n['id'],owner='plan',status='assigned',reason='由分镜负责',reportVersionId=report_id) for n in notes]
    env.save_adopt(eid,'asset_design',dict(productionNoteResponses=assignments),'handoff35')
    plan=env.plan86({'G01':[5000],'G02':[5000]})
    for shot, action, scene in zip(plan['shots'], ['抬起龙虾盘','搭车离开'], ['S01','S02']):
        shot.update(action=action,visibleRoles=[],propStates={},origin=dict(scene=scene,line='动作'))
    reference=env.image(env.art(eid,'asset_design')['project_id'],eid,'餐盘参考','prop')['versionId']
    wb.mark_image(eid,reference,'required',[s['id'] for s in plan['shots']],command_id='bind35')
    def response(k,status,reason):
        return dict(id=k,owner='plan',status=status,whereIds=['S01'],reason=reason)
    old=[dict(response(k,'pending','待核实'),reportVersionId=report_id) for k in ('P01','P02')]
    vid,_=env.save_adopt(eid,'plan',dict(plan,productionNoteResponses=old),'board35')
    initial=len(env.codex.calls)+len(env.ag.calls)
    env.drain(wb.submit_review(vid,'first35')['runId'])
    assert len(env.codex.calls)+len(env.ag.calls)==initial+2
    first = wb.adoption_gate(vid)['review']['id']
    cid=run_record(env,eid,stage='plan',progressStage='plan')
    def counts():
        with env.db() as db:
            return db.execute("SELECT count(*) FROM task WHERE episode_id=?",(eid,)).fetchone()[0],sum(
                len(ex.calls) for ex in wb.executors.values() if hasattr(ex,'calls'))
    for key,status,reason in [('P01','applied','端盘动作已落实'),('P02','pending','交由08等待核实')]:
        scope=dict(field='productionNoteResponses',id=key,whereIds=['S01'],expectedResponse=response(key,status,reason))
        if status=='applied':
            scope['confirmedEvidence']=[dict(whereId='S01',quote='冻结稿无此句' if missing_quote else '抬起龙虾盘')]
        decision=wb._continuous_log(cid,'plan','expert_judgment',vid,reason,dict(decision='revise',localEdit=scope))
        wb._continuous_cursor(cid,nextRepair=dict(stage='plan',method='expert',reason=reason,
                              baseVersionId=vid,repairDecision=decision,localEdit=scope))
        before=counts()
        wb._expert_repair_step(cid)
        assert counts()==before
        registered = env.art(eid,'plan')['adopted_version_id']
        assert registered != vid
        wb._expert_repair_step(cid)
        assert counts()==before
        vid=env.art(eid,'plan')['adopted_version_id']
        assert vid == registered
        inherited = wb.adoption_gate(vid)['revisionAcceptance']
        assert inherited['firstReviewId'] == first
        assert inherited['inherited'] == ['G02']
        saved=wb._continuous_version(vid)
        assert saved['shots']==plan['shots']
        rows={r['id']:r for r in saved['productionNoteResponses']}
        if key=='P01':
            assert rows['P02']==old[1]
        assert rows['P01']['status']==('pending' if missing_quote else 'applied')
        if not missing_quote:
            assert rows['P01']['evidence']==[dict(whereId='S01',quote='抬起龙虾盘')]
    assert rows['P02']['owner']=='plan' and rows['P02']['reason']=='交由08等待核实'
