"""07 order assembly and recovery with simulated writers, reviewers and providers."""
import json

import pytest

from test_image_assess import reply
from test_imageproof import sample, checks
from workbench import imageproof, imageorder
from workbench.errors import Rejected
from workbench.executors.fake import draft


PLAIN = '球场管理员戴砖红色遮阳帽，胸前挂一枚银色短哨。全图无字，帽子及服装均保持素面。'


def test_blank_uniform_never_creates_a_lettering_exception():
    ctx = dict(card=dict(kind='identity'), roles={}, characters=[dict(identity='球场管理员')], specified=[])
    for text in (PLAIN, '一名管理员。', '胸前挂着哨子，衣服没有文字。'):
        order = imageorder.assemble(text, '', lettering=imageproof._lettering(ctx, text))
        assert order.startswith(text) and '全图无字' in order and '指定字样' not in order
    for name in ('MILO', 'LEO'):
        role = f'胸前白色{name}字样，背面无字。'
        fixed = dict(ctx, roles={name: dict(detail=role)})
        order = imageorder.assemble(role, '全图无字。', lettering=imageproof._lettering(fixed, role))
        assert order.startswith(role) and '全图无字' not in order and '指定字样' in order
        assert '指定字样' in imageproof._lettering(fixed, '沿用固定服装。')
        prop = dict(fixed, card=dict(kind='prop'))
        assert '指定字样' not in imageproof._lettering(prop, name+' 的推杆。')


def test_resume_only_missing_uniform_after_old_assembly_rejection(tmp_path, monkeypatch):
    from test_continuous_images import fixture
    from test_continuous_wake import run_record
    env, eid, vid = fixture(tmp_path)
    wb = env.wb
    design = wb._continuous_version(env.art(eid, 'asset_design')['adopted_version_id'])
    staff = dict(id='staff', kind='character', roleId='afu', stateId='default', title='管理员',
                 sceneIds=['场01'], description='管理员和短哨', imagePrompt=PLAIN, full=PLAIN)
    base, _ = env.save_adopt(eid, 'asset_design', dict(design, assets=[*design['assets'], staff]), 'staff')
    cid = run_record(env, eid, stage='assets', phase='images', progressStage='asset_design')
    bell = wb._need(eid, 'bell')
    with env.db() as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)', (bell['id'], vid))
    wb.adopt_asset_needs(eid, {'bell': dict(versionId=vid, revision=bell['revision'])}, 'keep', continuous_id=cid)
    old = wb._need(eid, 'bell')
    wb._image_state(cid, 'staff', libraryChecked=True, libraryVerified=True)
    env.codex.image_prompt_script = [lambda req: dict(action='revise', reason='没有指定服装字样')]
    with monkeypatch.context() as legacy:
        legacy.setattr(imageproof, '_lettering', lambda *_: '指定字样：保留服装字样。')
        with env.db() as db:
            proof = imageproof._proof(wb, db, cid, eid, staff, PLAIN, '')
        assert imageproof._ask(wb, cid, proof)[0]['action'] == 'revise'
    before = len(env.codex.calls)
    wb._continuous_update(cid, state='paused')
    with env.db() as db:
        db.execute("UPDATE artifact SET revision=revision+1 WHERE episode_id=? AND stage='asset_design'", (eid,))
    wb._continuous_update(cid, state='running')
    # Count the pre-payment decision at its actual boundary. A character with
    # a stateId also needs a separate visual observation of the adopted image.
    assess = wb.assess_images
    def observe(episode, images, *args, **kwargs):
        assert len(env.codex.calls) == before + 1 and env.images.sent == 1
        assert episode == eid and images == [wb._need(eid, 'staff')['adopted_version_id']]
        assert kwargs['context']['observationOnly']
        return assess(episode, images, *args, **kwargs)
    monkeypatch.setattr(wb, 'assess_images', observe)
    assert wb._continuous_images(cid)
    assert wb._need(eid, 'bell') == old
    assert wb._need(eid, 'staff')['adopted_version_id']
    assert env.art(eid, 'asset_design')['adopted_version_id'] == base
    assert [call.purpose for call in env.codex.calls[before:]] == ['revise', 'image_assess']
    assert env.images.sent == 1 and len(wb.episode_batches(eid)) == 1
    state, = [s for s in wb.cast_matrix(eid)['roleStates'] if s['needKey'] == 'staff']
    assert state['confirmed'] and state['imageId'] == wb._need(eid, 'staff')['adopted_version_id']
    assert len(checks(env)) == 2 and PLAIN in checks(env)[-1]['full']


def test_plain_order_is_approved_once_then_sent_verbatim(tmp_path, monkeypatch):
    env, wb, cid, eid = sample(tmp_path)
    need = wb._need(eid, 'bell')
    wb.set_asset_need(eid, 'bell', need['revision'], 'edit_prompt', 'brief', prompt=PLAIN)
    need = wb._need(eid, 'bell')
    sent = []
    submit = env.images.submit
    def capture(request):
        sent.append(request['prompt'])
        return submit(request)
    monkeypatch.setattr(env.images, 'submit', capture)
    before = len(env.codex.calls)
    proof = imageproof.ensure(wb, cid, need, PLAIN)
    assert '指定字样' not in proof['full'] and PLAIN in proof['full']
    wb._image_generate(cid, need)
    assert len(env.codex.calls) == before + 1
    assert sent == [checks(env)[0]['full']] == [proof['full']]
    assert env.images.sent == 1


def test_revision_change_reuses_rejected_check_and_writer_without_a_new_task(tmp_path):
    env, wb, cid, eid = sample(tmp_path)
    need = wb._need(eid, 'bell')
    raw = need['image_prompt']
    env.codex.image_prompt_script = [lambda req: dict(action='revise', reason='门铃位置不明')]
    env.codex.script = [reply(dict(prompt=raw))]
    before = len(env.codex.calls)
    with pytest.raises(Rejected, match='门铃位置不明'):
        imageproof.ensure(wb, cid, need, raw)
    assert len(env.codex.calls) == before + 2
    wb._continuous_update(cid, state='paused')
    with env.db() as db:
        db.execute("UPDATE artifact SET revision=revision+1 WHERE episode_id=? AND stage='asset_design'", (eid,))
        task_count = db.execute('SELECT count(*) FROM task').fetchone()[0]
    wb._continuous_update(cid, state='running')
    with pytest.raises(Rejected, match='门铃位置不明'):
        imageproof.ensure(wb, cid, need, raw)
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM task').fetchone()[0] == task_count
    assert len(env.codex.calls) == before + 2 and not wb.episode_batches(eid)
    wb.put_setting('step:'+eid+':assets', dict(form=dict(fields=dict(goal='画面')), revision=1, goal='右侧挂铃'))
    current = imageproof.ensure(wb, cid, need, raw)
    assert '右侧挂铃' in current['full'] and len(checks(env)) == 2
    assert imageproof.ensure(wb, cid, need, raw) == current
    assert len(env.codex.calls) == before + 3 and env.images.sent == 0


@pytest.mark.parametrize('real_edit', [False, True])
def test_assembled_preview_is_not_a_writable_card_field(tmp_path, real_edit):
    env, wb, _, eid = sample(tmp_path)
    art = env.art(eid, 'asset_design')
    old = wb._continuous_version(art['adopted_version_id'])['assets'][0]
    patch = dict(id='bell', full=old['imagePrompt'])
    if real_edit:
        patch['imagePrompt'] = '铜制门铃挂在门框右侧。'
    job = wb.create_task(eid, 'asset_design', '只改门铃图', base_version_id=art['adopted_version_id'],
                         manuscript_scope={'assets': ['bell']}, command_id='revise-bell')
    env.codex.script = [lambda req: draft(req, assets=json.dumps([patch]))] * 2
    env.drain(job['runId'])
    after = env.art(eid, 'asset_design')
    assert len(after['versions']) == len(art['versions']) + int(real_edit)
    if real_edit:
        assert after['versions'][-1]['content']['assets'] == [dict(old, imagePrompt=patch['imagePrompt'])]
    assert after['adopted_version_id'] == art['adopted_version_id'] and env.images.sent == 0
