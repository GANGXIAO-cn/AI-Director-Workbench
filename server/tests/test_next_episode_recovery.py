"""Resume interrupted local steps without repeating generation or expert choices."""
from unittest.mock import patch
import json
import pytest

from helpers import Env
from test_asset_worksheet import prepare
from test_continuous_wake import run_record
from test_image_assess import reply
from workbench import worksheetrefs
from workbench.db import transaction, dumps
from workbench.errors import Conflict, Rejected
from workbench.executors.base import ExecOutcome

@pytest.mark.parametrize("after_batch", [False, True])
@pytest.mark.parametrize("editing", [False, True])
def test_interrupted_before_batch(tmp_path, after_batch, editing):
    root = tmp_path
    env, eid, _, _ = prepare(root / 'image-prepare-stop')
    wb = env.wb
    cid = run_record(env, eid)
    need = wb._need(eid, 'platform')
    edit = None
    if editing:
        pid = wb.episode_view(eid)['episode']['project_id']
        original = env.image(pid,eid,name='原站台',category='scene')['versionId']
        with env.db() as db:
            db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],original))
        edit = dict(prompt='只修站台标识',versionId=original,instruction='修站台标识')
    prepare_batch = wb.prepare_asset_batch
    def interrupt(*args, **kwargs):
        if after_batch:
            prepare_batch(*args, **kwargs)
        raise InterruptedError('模拟工作台停在保存待出图之后')
    with patch.object(wb, 'prepare_asset_batch', side_effect=interrupt):
        try:
            wb._image_generate(cid, need, edit=edit)
        except InterruptedError:
            pass
        else:
            raise AssertionError('故障注入未触发')
    assert wb._need(eid, 'platform')['revision'] == need['revision'] + 1
    assert not wb._image_state(cid, 'platform').get('pendingBatch')
    wb._image_generate(cid, wb._need(eid, 'platform'), edit=edit)
    state = wb._image_state(cid, 'platform')
    assert env.images.sent == 1
    assert len(state['batchIds']) == 1
    assert len(state['attempts']) == 1
    wb._image_need_round(cid, wb._need(eid, 'platform'))
    assert env.images.sent == 1


def test_interrupted_preparation_still_rejects_changed_command(tmp_path):
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    with patch.object(wb, 'prepare_asset_batch', side_effect=InterruptedError):
        with pytest.raises(InterruptedError):
            wb._image_generate(cid, wb._need(eid, 'platform'))
    need = wb._need(eid, 'platform')
    wb.set_asset_need(eid, 'platform', need['revision'], 'edit_prompt', 'director-new-prompt',
                      prompt='导演改变后的站台', continuous_id=cid)
    with pytest.raises(Conflict, match='同一命令号'):
        wb._image_generate(cid, wb._need(eid, 'platform'))
    assert env.images.sent == 0
    assert wb._need(eid, 'platform')['image_prompt'] == '导演改变后的站台'


@pytest.mark.parametrize('title_match', [False, True])
def test_role_matched_by_worksheet_title(tmp_path, title_match):
    root = tmp_path
    env = Env(root / 'role-alternate-alias')
    wb = env.wb
    _, eid = env.new_episode(config='puggy', code='E29')
    env.adopt_story(eid)
    env.script(eid)
    # Explicit role names are authoritative. A title alone must never identify a character.
    with env.db() as db:
        assert wb._resolve_fixed_role_id(db,eid,'shopper','女主人固定身份图','女主人身份原图') is None
    characters = dict(characters=[dict(id='shopper', name='女主人', identity='试鞋顾客', goal='试鞋', behavior='整理鞋盒', appearance='红色卷发', identityRequired=True)])
    with transaction(wb.db_path) as db:
        db.execute("UPDATE version SET content=? WHERE id=(SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='characters')", (dumps(characters),eid))
    item = dict(id='owner-ref', kind='character', title='女主人固定身份图', roleId='shopper', stateId='default', description='女主人身份原图', imagePrompt='复用女主人原图')
    if not title_match:
        item['title'] = '试鞋顾客身份图'
    env.save_adopt(eid, 'asset_design', dict(strategy='lightweight', assets=[item]), 'audit-role-assets')
    need = wb._need(eid, 'owner-ref')
    fixed = wb.use_fixed_role(eid, 'woman', 'read-registered-woman')['versionId']
    assert need['adopted_version_id'] == fixed and env.images.sent == 0
    cid = run_record(env, eid)
    wb._image_fill_records(cid, [need])
    roster = wb.cast_matrix(eid)['roster']['shopper']
    assert roster['assetVersionId'] == fixed
    with env.db() as db:
        standard = wb._fixed_standards(db, eid)['shopper']
    assert standard['id'] == 'woman'
    assert roster['appearance'] == standard['text']
    with pytest.raises(Rejected, match='逐字引用'):
        wb.set_role_baseline(eid, 'shopper', fixed, '自编外观', command_id='wrong-appearance')
    wrong = wb.use_fixed_role(eid, 'milo', 'read-milo')['versionId']
    with pytest.raises(Rejected, match='不匹配现行角色基准'):
        wb.set_role_baseline(eid, 'shopper', wrong, command_id='wrong-shopper')
    with pytest.raises(Rejected, match='不匹配现行角色基准'):
        wb.set_role_baseline(eid, 'unrelated-clerk', fixed, command_id='wrong-role')
    assert env.images.sent == 0


def test_single_candidate_replaced(tmp_path):
    root = tmp_path
    env = Env(root / 'selection-single-candidate')
    wb = env.wb
    pid,eid = env.new_episode(code='E29',spec_overrides=dict(targetDuration='story_driven'))
    env.adopt_story(eid)
    env.script(eid)
    assets = [dict(id='scene-one',kind='scene',title='第一组空景',description='空门廊',imagePrompt='空门廊',sceneIds=['场01']),
              dict(id='prop-two',kind='prop',title='第二组道具',description='小盒',imagePrompt='小盒',sceneIds=['场02'])]
    env.save_adopt(eid, 'asset_design', dict(strategy='lightweight',assets=assets), 'audit-two-needs')
    original=env.image(pid,eid,name='原空景',category='scene',rgb=(20,30,40))['versionId']
    fixed=env.image(pid,eid,name='修后空景',category='scene',rgb=(30,45,55))['versionId']
    prop=env.image(pid,eid,name='小盒',category='prop',rgb=(40,45,55))['versionId']

    def adopt_need(key, vid, command, cid=None):
        need=wb._need(eid,key)
        with transaction(wb.db_path) as db:
            db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],vid))
        wb.adopt_asset_needs(eid,{key:dict(versionId=vid,revision=need['revision'])},command,continuous_id=cid)

    adopt_need('scene-one',original,'use-original-scene')
    adopt_need('prop-two',prop,'use-prop')
    plan=env.plan86({'G01':[5000],'G02':[5000]})
    for i,shot in enumerate(plan['shots'], start=1):
        shot.update(origin=dict(scene=f'场{i:02d}'),visibleRoles=[],propStates={})
    plan_id,_=env.save_adopt(eid,'plan',plan,'audit-plan')
    plan=wb._continuous_version(plan_id)
    cid=run_record(env,eid)
    calls=[]

    def model(req):
        from workbench.executors.fake import sections
        segments=json.loads(sections(req.prompt)['judgment_materials'])['segments']
        calls.append([s['segment'] for s in segments])
        return reply(dict(segments={s['segment']:[dict(key=c['key'],shots=c['shots']) for c in s['candidates']] for s in segments}))(req)

    def disconnect(req):
        model(req)
        return ExecOutcome(False,error_class='submission_unknown',diagnostic='模拟已提交但断线，原结果待核对')

    env.codex.script=[model,disconnect]
    worksheetrefs.select(wb,cid,eid,plan_id,plan,wb.cast_matrix(eid))
    assert calls == [['G01','G02']], calls
    adopt_need('scene-one',fixed,'adopt-repaired-scene',cid)
    wb._continuous_cursor(cid,reviewReplacements={original:fixed})
    wb._apply_review_replacements(cid,eid)
    worksheetrefs.select(wb,cid,eid,plan_id,plan,wb.cast_matrix(eid))
    assert wb._need(eid,'prop-two')['adopted_version_id'] == prop
    assert calls == [['G01','G02']]
    worksheetrefs.select(wb,cid,eid,plan_id,plan,wb.cast_matrix(eid))
    assert calls == [['G01','G02']]
    with env.db() as db:
        refs = wb._plan_review_refs(db,eid,plan)
    assert refs[fixed]['shots'] == ['S01']
    assert refs[prop]['shots'] == ['S02']
    assert original not in refs
    # Reuse is limited to the expert-approved replacement and unchanged peers.
    with env.db() as db:
        completed = db.execute("SELECT r.* FROM run r JOIN task t ON t.id=r.task_id WHERE t.episode_id=? AND r.purpose='revise' ORDER BY r.created_at DESC", (eid,)).fetchone()
        operations, stale = worksheetrefs.referenceops.decisions(db,eid,plan)
    prior = worksheetrefs._selection_material(wb, completed['manifest_relpath'])
    material = dict(segments=[prior['segments'][1]],referenceDecisions=operations,staleReferenceDecisions=stale)
    assert worksheetrefs.retained_selection(wb,cid,eid,plan_id,material)
    incomplete = dict(material,referenceDecisions=[dict(op,shots=[]) for op in operations])
    assert worksheetrefs.retained_selection(wb,cid,eid,plan_id,incomplete) is None
    changed = dict(material,segments=[dict(material['segments'][0],referenceUse='改变用途')])
    assert worksheetrefs.retained_selection(wb,cid,eid,plan_id,changed) is None
    # Older services may already have sent the redundant request. Recover the
    # known selection without resending it or rewriting the unknown receipt.
    interrupted = wb.create_task(eid,'plan','按既定分镜选图',discussion_only=True,
        workspace_revision=env.art(eid,'plan')['revision'],
        bounded_judgment=dict(kind='采用素材逐段选图',materials=material),
        command_id=f'{cid}:judgment:采用素材逐段选图:{plan_id}:legacy-unknown')['runId']
    with transaction(wb.db_path) as db:
        wb._finish(interrupted,'failed',reason='submission_unknown',diagnostic='原请求结果未知',db=db)
    wb._continuous_cursor(cid,stage='plan',phase='judgment',judgmentKind='采用素材逐段选图',queue=[interrupted],
        judgmentReceipts={f'采用素材逐段选图:{plan_id}':dict(attempts=[dict(runId=interrupted)])})
    wb._continuous_execute(cid)
    assert not wb._continuous_record(cid)['cursor']['queue']
    assert calls == [['G01','G02']]
    with env.db() as db:
        assert db.execute('SELECT reason FROM run WHERE id=?',(interrupted,)).fetchone()[0] == 'submission_unknown'
