from test_continuous_finishing import finishing_fixture
from test_continuous_wake import run_record
from workbench import gridcontinuity, promptdraft


def fixture(tmp_path):
    env, case, old, _ = finishing_fixture(tmp_path, scoped=True)
    plan = case['plan']
    for segment in plan['segments']:
        segment['strategy'] = 'grid'
    plan_id, _ = env.save_adopt(case['eid'], 'plan', plan, 'boards')
    env.wb._continuous_update(old, state='failed')
    cid = run_record(env, case['eid'])
    grids = env.wb._grid_artwork(cid, case['eid'], plan_id)
    return env, case, cid, plan_id, grids


def test_new_run_reuses_boards_even_when_reference_order_changes(tmp_path):
    env, case, old, plan_id, grids = fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    count = env.images.sent
    for board in grids.values():
        board['inputs'].reverse()
    wb._continuous_cursor(old, gridArtwork=grids)
    wb._continuous_update(old, state='failed')
    cid = run_record(env, eid)
    resumed = wb._grid_artwork(cid, eid, plan_id)
    assert {k: v['versionId'] for k, v in resumed.items()} == {k: v['versionId'] for k, v in grids.items()}
    assert env.images.sent == count
    assert all(len(s['refs']) == 1 for s in promptdraft.draft(wb, eid, bindings_only=True)['segments'].values())


def test_resuming_board_keeps_expert_cell_release(tmp_path):
    env, case, old, plan_id, grids = fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    image = grids['G01']['versionId']
    before = wb.grid_bindings(eid, image)
    cell = before[3]
    wb._set_grid_cell(eid, image, cell['cell'], cell['revision'], None, None, None, 'release-cell',
                      expert_run=old, checked_plan=plan_id, decision='本格的用途已取消',
                      required_use=wb._continuous_image_rule(eid, image))
    wb._continuous_update(old, state='done')
    count = env.images.sent
    wb._grid_artwork(run_record(env, eid), eid, plan_id)
    after = wb.grid_bindings(eid, image)
    assert after[3]['shot_id'] is None and after[3]['revision'] == cell['revision'] + 1
    assert after[:3] + after[4:] == before[:3] + before[4:]
    assert env.images.sent == count


def test_legacy_duplicate_boards_are_reconciled_before_prompt_drafting(tmp_path):
    env, case, old, plan_id, grids = fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    all_images = [g['versionId'] for g in grids.values()]
    # Reproduce E18: prior runs' generated boards still carry automatic scope.
    for n in range(2):
        for index, sid in enumerate(grids):
            image = env.image(case['pid'], eid, sid + ' old board', 'grid', grid=True, rgb=(n+40, index+2, 3))
            vid = image['versionId']; all_images.append(vid)
            shots = [s['id'] for s in case['plan']['shots'] if s['segment'] == sid]
            wb._continuous_bind(old, vid, shots, plan_id, 'grid:' + sid, str(n), '旧轮九宫格', None)
            wb.set_cast(eid, sid, '阿福', 'ok', vid, opening_confirmed=True, note='旧轮九宫格角色绑定')
    import pytest
    from workbench.errors import Rejected
    with pytest.raises(Rejected, match='多张九宫格'):
        promptdraft.draft(wb, eid, bindings_only=True)
    wb._continuous_update(old, state='failed')
    cid = run_record(env, eid)
    count = env.images.sent
    wb._grid_artwork(cid, eid, plan_id)
    assert env.images.sent == count
    segments = promptdraft.draft(wb, eid, bindings_only=True)['segments']
    for sid, board in grids.items():
        assert [r['assetVersionId'] for r in segments[sid]['refs']] == [board['versionId']]
    assert all(wb.asset_bytes(vid) for vid in all_images)
    # A repeated pass changes neither choices nor generation count.
    wb._grid_artwork(cid, eid, plan_id)
    assert env.images.sent == count


def test_releasing_old_grid_keeps_director_scope(tmp_path):
    env, case, cid, plan_id, grids = fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    old = grids['G01']['versionId']
    wb.mark_image(eid, old, 'required', requirement=dict(targetSegments=['G02'], reason='导演要求保留'))
    wb._continuous_bind(cid, old, ['S01'], plan_id, 'grid:G01', 'auto', '系统附加', wb._continuous_image_rule(eid, old))
    gridcontinuity.reconcile(wb, cid, eid, plan_id, {'G02': grids['G02']})
    rule = wb._continuous_image_rule(eid, old)
    assert rule['targetSegments'] == ['G02']
    assert rule['selectedBy'] == 'user'
    assert rule['autoBindings']['grid:G01']['inactive']
    wb._continuous_update(cid, state='done')
    assert 'G01' not in gridcontinuity.restore(wb, run_record(env,eid), eid)
    assert wb.asset_bytes(old)


def test_changed_storyboard_regenerates_only_affected_segment(tmp_path):
    env, case, old, plan_id, grids = fixture(tmp_path)
    wb, eid = env.wb, case['eid']
    case['plan']['segments'][0]['gridPrompt'] = '改为近景看清主角面部'
    plan_id, _ = env.save_adopt(eid, 'plan', case['plan'], 'changed-board')
    wb._continuous_update(old, state='failed')
    cid = run_record(env, eid)
    count = env.images.sent
    result = wb._grid_artwork(cid, eid, plan_id)
    assert env.images.sent == count + 1
    assert result['G01']['versionId'] != grids['G01']['versionId']
    assert result['G02']['versionId'] == grids['G02']['versionId']
    assert wb._continuous_image_rule(eid, grids['G01']['versionId']) is None
    assert wb.asset_bytes(grids['G01']['versionId'])


def test_prompt_repair_resolves_grid_bindings_before_request(tmp_path, monkeypatch):
    import json
    import pytest
    from test_image_assess import reply
    from workbench.continuous import Halt
    from workbench.executors.fake import draft, sections

    env, case, cid, plan_id, grids = fixture(tmp_path)
    wb = env.wb
    calls = []
    before = env.images.sent
    prompts = promptdraft.draft(wb, case['eid'])
    art = env.art(case['eid'], 'prompts')
    base = wb.save_manual(art['id'], art['versions'][-1]['id'], prompts, 'grid-prompts')['versionId']
    wb._continuous_internal_version(cid, base)
    old_board = env.image(case['pid'], case['eid'], '旧轮九宫格', 'grid', grid=True, rgb=(40,2,3))['versionId']
    shots = [shot['id'] for shot in case['plan']['shots'] if shot['segment']=='G02']
    wb._continuous_bind(cid, old_board, shots, plan_id, 'grid:G02', 'old', '旧轮九宫格', None)
    from workbench.errors import Rejected
    with pytest.raises(Rejected, match='多张九宫格'):
        promptdraft.draft(wb, case['eid'], bindings_only=True)
    wb.save_episode_expert(case['eid'], 'codex')
    wb._continuous_cursor(cid, nextRepair=dict(stage='prompts', method='patch', reason='图片绑定冲突', baseVersionId=base))
    from workbench import promptbindings
    from workbench.executors.fake import official_segment_text
    check = promptbindings.check_current
    def interrupt_after_reconciliation(*args, **kwargs):
        check(*args, **kwargs)
        raise Halt()

    def revise(req):
        packet = sections(req.prompt)
        scope = json.loads(packet['prompt_scaffold'])
        assert '图片绑定冲突' in req.prompt and list(scope) == ['G02']
        assert [ref['assetVersionId'] for ref in scope['G02']['refs']] == [grids['G02']['versionId']]
        calls.append(list(scope))
        shots = json.loads(packet['plan_layout'])['shots']
        return draft(req, segments=json.dumps({'G02':{'txt':official_segment_text(shots, 'The dog steps back.'), 'sound':{}}}))

    baseline = len(env.codex.calls)
    env.codex.script = [revise]
    with monkeypatch.context() as interrupted:
        interrupted.setattr(promptbindings, 'check_current', interrupt_after_reconciliation)
        with pytest.raises(Halt):
            wb._expert_repair_step(cid)
    assert wb._continuous_record(cid)['cursor']['nextRepair']['segments'] == ['G02']
    wb._expert_repair_step(cid)
    wb._expert_repair_step(cid)
    assert calls == [['G02']]
    assert not any('仅定位有具体内容依据的问题段' in req.prompt for req in env.codex.calls[baseline:])
    result = wb._continuous_version(env.art(case['eid'], 'prompts')['adopted_version_id'])
    assert result['segments']['G01'] == prompts['segments']['G01']
    assert 'The dog steps back.' in result['segments']['G02']['txt']
    assert env.images.sent == before and not wb._continuous_record(cid)['cursor'].get('nextRepair')
