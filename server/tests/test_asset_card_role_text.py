"""A repaired card keeps the cast, and the expert approves the exact paid order."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_image_assess import reply
from test_imageproof import checks
from workbench import imageproof
from workbench.continuous import Halt
from workbench.errors import Rejected
from workbench.executors.fake import draft, sections


def passengers(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    env.adopt_story(eid)
    cast = wb._continuous_version(env.art(eid, 'characters')['adopted_version_id'])
    cast['characters'].append(dict(id='passengers', name='乘客群', identity='七只乘车的动物',
                                   goal='登车', behavior='排队检票', identityRequired=True))
    env.save_adopt(eid, 'characters', cast, 'add-passengers')
    env.save_adopt(eid, 'script', dict(scenes=[
        dict(id='场01', heading='车站 日', action='七只乘客各背一只行李箱，高举正面印着“TICKET”的硬纸车票。站牌写着“GOLD”。')]))
    wb.set_optional_stage(eid, 'stress', True, '继承剧本')
    wb.open_stage(eid, 'asset_design')
    wb.set_cooperation_mode(eid, 'expert', 'advanced')
    card = dict(id='passengers', title='乘客群', kind='character', roleId='passengers',
                stateId='default', sceneIds=['场01'], dependsOn=[], description='兔子带队，绵羊背旅行包。',
                imagePrompt='灰白色毛发的兔子，背着小行李箱；其后依次是 2 只毛色蓬松、背着旅行包的绵羊，'
                            '2 只背着小行囊、系着素色小围巾的浣熊，以及 2 只手拿旅行袋的普通兔子。',
                imageText=[dict(sceneId='场01', object='打头兔子的车票', position='正面', text='TICKET')])
    corrected = dict(card, description='七只乘客各背一只行李箱并高举车票。',
                     imagePrompt='灰白色毛发的兔子，背着小行李箱；其后依次是 2 只毛色蓬松的绵羊、'
                                 '2 只系着素色小围巾的浣熊和 2 只普通兔子。每只乘客背着行李箱并高举车票。',
                     imageText=[dict(sceneId='场01', object='七只乘客各自高举的车票', position='正面', text='TICKET')])
    env.save_adopt(eid, 'asset_design', dict(strategy='lightweight', assets=[card]))
    return env, eid, card, corrected


@pytest.mark.parametrize('alter_appearance', [False, True])
def test_named_writer_can_change_props_but_not_appearance(tmp_path, alter_appearance):
    env, eid, card, corrected = passengers(tmp_path)
    wb = env.wb
    base = env.art(eid, 'asset_design')['adopted_version_id']
    job = wb.create_task(eid, 'asset_design', '统一行李箱和车票', base_version_id=base,
                         local_edit=dict(field='assets', id=card['id']), command_id='one-card')
    rid = job['runId']
    contract, = [entry for entry in wb.run_manifest(rid)['manifest']['inputs'] if entry['name'] == '本卡须保留的外观原文']
    text = wb.store.read_blob(contract['sha256']).decode()
    assert '毛色蓬松' in text and '素色小围巾' in text and '旅行包' not in text
    if alter_appearance:
        corrected['imagePrompt'] = corrected['imagePrompt'].replace('灰白色毛发', '黑色毛发')
    env.codex.script = [lambda req: draft(req, assets=[corrected])] * 2
    env.drain(rid)
    with env.db() as db:
        run = db.execute('SELECT * FROM run WHERE id=?', (rid,)).fetchone()
        written = db.execute('SELECT content FROM version WHERE source_run_id=?', (rid,)).fetchall()
    if alter_appearance:
        assert run['status'] == 'failed' and run['format_attempts'] == 1 and not written
        assert '灰白色毛发的兔子' in run['diagnostic'] and '旅行包' not in run['diagnostic']
    else:
        assert run['status'] == 'succeeded' and not run['format_attempts'], run['diagnostic']
        assert len(written) == 1 and json.loads(written[0][0])['assets'] == [corrected]
    assert wb._continuous_version(base)['assets'] == [card] and not env.images.sent


def test_recovered_lettering_and_props_require_one_new_full_approval(tmp_path, monkeypatch):
    env, eid, original, corrected = passengers(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    key = original['id']
    sent = []
    submit = env.images.submit

    def capture(req):
        sent.append(req['prompt'])
        return submit(req)

    monkeypatch.setattr(env.images, 'submit', capture)
    env.codex.image_prompt_script = [lambda req: dict(
        action='revise', reason='行李和车票', imageText=corrected['imageText'],
        findings=[dict(target='event', reason='七只乘客都要背行李箱、高举车票。'),
                  dict(target='lettering', reason='每张正面可见的车票都要印上 TICKET。')])]
    env.codex.script = [reply(dict(prompt=corrected['imagePrompt']))]
    wb._image_generate(cid, wb._need(eid, key))
    old, new = checks(env)
    assert old['specified'] == original['imageText'] and new['specified'] == corrected['imageText']
    writer, = [json.loads(sections(call.prompt)['judgment_materials']) for call in env.codex.calls
               if '仅修本卡未通过的生图要求' in call.prompt]
    assert writer['review'][0]['evidence']['specified'] == corrected['imageText']
    assert sent == [new['full']] and '每只乘客背着行李箱' in sent[0]
    assert '七只乘客各自高举的车票（正面）只写「TICKET」' in sent[0]
    assert '旅行包' not in sent[0] and '打头兔子的车票' not in sent[0]
    art = env.art(eid, 'asset_design')
    assert wb._continuous_version(art['adopted_version_id'])['assets'] == [original]
    need = wb._need(eid, key)
    before = len(env.codex.calls)
    proof = imageproof.ensure(wb, cid, need, need['image_prompt'])
    assert len(env.codex.calls) == before and proof['full'] == sent[0]
    with env.db() as db:
        assert imageproof.valid(wb, db, proof)
        with monkeypatch.context() as patch:
            changed = dict(original, imageText=[dict(original['imageText'][0], position='左上')])
            patch.setattr(imageproof, '_current', lambda *args: (changed, proof['source']))
            assert not imageproof.valid(wb, db, proof)


@pytest.mark.parametrize('wrong', ['ADMIT ONE', 'GOLD'])
@pytest.mark.parametrize('also_revise_picture', [False, True])
def test_recovery_cannot_invent_or_drop_cited_words(tmp_path, wrong, also_revise_picture):
    env, eid, original, corrected = passengers(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    before = len(env.codex.calls)
    env.codex.image_prompt_script = [lambda req: dict(
        action='revise', reason='更正物件位置', imageText=[dict(corrected['imageText'][0], text=wrong)],
        findings=[dict(target='event', reason='举起车票')] if also_revise_picture else [])]
    with pytest.raises(Rejected, match='原文'):
        wb._image_generate(cid, wb._need(eid, original['id']))
    assert not env.images.sent and not wb.episode_batches(eid)
    assert len(checks(env)) == 1 and len(env.codex.calls) == before + 1


def test_costume_inscription_after_a_comma_is_protected_but_ticket_is_editable(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    original = '检票员穿着深蓝制服，上面印有“STAFF, 07”，手举印有“TICKET”的车票。'
    context = dict(card=dict(kind='character'), roles={}, characters=[], specified=[])
    with env.db() as db:
        protected = imageproof.role_passages(env.wb, db, eid, original)
    imageproof.check_passages(protected, original.replace('手举印有“TICKET”的车票', '手提旅行箱'))
    with pytest.raises(imageproof.RoleTextChanged):
        imageproof.check_passages(protected, original.replace('STAFF, 07', 'VISITOR'))
    assert '服装字样' in imageproof._lettering(context, original)
    assert '全图无字' in imageproof._lettering(context, original.replace('，上面印有“STAFF, 07”', ''))


@pytest.mark.parametrize("change_writer", [False, True])
def test_uncorrected_order_resumes_at_the_writer_that_returned_it(tmp_path, monkeypatch, change_writer):
    from test_continuous_images import fixture
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='assets', phase='images', progressStage='asset_design')
    wb._image_state(cid, 'bell', libraryChecked=True, libraryVerified=True)
    art = env.art(eid, 'asset_design')
    wb.initialize_asset_worksheet(eid, art['adopted_version_id'], 'worksheet')
    raw = wb._need(eid, 'bell')['image_prompt']
    env.codex.image_prompt_script = [lambda req: dict(action='revise', reason='门铃应移到门框右侧')]
    env.codex.script = [reply(dict(prompt=raw)), reply(dict(prompt='铜制门铃挂在门框右侧。'))]
    with pytest.raises(Halt):
        wb._continuous_images(cid)
    stopped = wb._continuous_record(cid)
    assert stopped['state'] == 'failed' and not stopped['cursor'].get('nextRepair')
    assert len(checks(env)) == 1 and not env.images.sent
    before = len(env.codex.calls)
    monkeypatch.setattr(wb, '_continuous_finish_stages', lambda owner: False)
    assert wb.changed_continuous_runs(now=wb.clock()+600) == []
    assert len(env.codex.calls) == before and not env.images.sent
    previous_writer = env.codex.calls[-1].model
    if change_writer:
        wb.save_stage_executor(art['id'], 'create', 'codex', 'new-writer')
    result = wb.resume_continuous(cid, command_id='changed-writer' if change_writer else 'same-writer')
    assert result['state'] == 'running', result['reason']
    assert len(env.codex.calls) == before + 2
    assert env.codex.calls[before].model == ('new-writer' if change_writer else previous_writer)
    assert len(checks(env)) == 2
    assert '门框右侧' in checks(env)[-1]['full'] and env.images.sent == 1
    assert env.art(eid, 'asset_design')['adopted_version_id'] == art['adopted_version_id']


def test_repeating_the_same_citations_is_not_a_revision(tmp_path):
    env, eid, original, _ = passengers(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    env.codex.image_prompt_script = [lambda req: dict(
        action='revise', reason='应改为七张车票', imageText=original['imageText'])]
    with pytest.raises(imageproof.Unapproved, match='应改为七张车票'):
        wb._image_generate(cid, wb._need(eid, original['id']))
    assert not env.images.sent and not wb.episode_batches(eid) and len(checks(env)) == 1


def test_invalid_source_is_scoped_to_one_order_without_rewriting_the_list(tmp_path, monkeypatch):
    env, eid, original, _ = passengers(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='assets', phase='images', progressStage='asset_design')
    key = original['id']
    wb._image_state(cid, key, libraryChecked=True, libraryVerified=True)
    broken = dict(original, imageText=[dict(original['imageText'][0], text='ADMIT ONE')])
    monkeypatch.setattr(imageproof, '_current', lambda *args: (broken, original['imagePrompt']))
    before = len(env.codex.calls)
    with pytest.raises(Halt):
        wb._continuous_images(cid)
    result = wb._continuous_record(cid)
    assert result['state'] == 'failed' and '英文原文' in result['reason']
    assert not result['cursor'].get('nextRepair')
    stopped, = result['cursor']['stoppedNeeds']
    assert stopped['key'] == key and stopped['promptRun'] is None
    assert len(env.codex.calls) == before and not env.images.sent


def test_bad_expert_findings_allow_only_one_format_correction(tmp_path):
    env, eid, original, _ = passengers(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage='asset_design', progressStage='asset_design')
    env.codex.image_prompt_script = [lambda req: dict(
        action='revise', reason='车票位置', imageText=original['imageText'], findings=1)] * 2
    for _ in range(2):
        with pytest.raises(imageproof.Unapproved, match='有效的专家决定'):
            wb._image_generate(cid, wb._need(eid, original['id']))
    assert not env.images.sent and not wb.episode_batches(eid) and len(checks(env)) == 2


def test_unapproved_card_never_reopens_the_checklist_or_resends_approved_cards(tmp_path, monkeypatch):
    from test_continuous_images import fixture
    env, eid, _ = fixture(tmp_path)
    wb = env.wb
    art = env.art(eid, 'asset_design')
    design = wb._continuous_version(art['adopted_version_id'])
    added = dict(design['assets'][0], id='chain', title='吊链', imagePrompt='两节黄铜吊链。')
    vid, _ = env.save_adopt(eid, 'asset_design', dict(design, assets=design['assets']+[added]), 'chain')
    cid = run_record(env, eid, stage='assets', phase='images', progressStage='asset_design')
    wb._image_state(cid, 'bell', libraryChecked=True, libraryVerified=True)
    wb._image_state(cid, 'chain', libraryChecked=True, libraryVerified=True)
    seen = []

    def judge(req):
        key = json.loads(sections(req.prompt)['judgment_materials'])['imagePromptCheck']['key']
        seen.append((key, req.model))
        return dict(action='approve' if key == 'chain' or req.model == 'new-reviewer' else 'revise',
                    reason='核对门铃的固定位置')

    env.codex.image_prompt_script = [judge]*6
    env.codex.script = [reply(dict(prompt='铜制门铃安装在门框左侧。'))]
    with pytest.raises(Halt):
        wb._continuous_images(cid)
    stopped = wb._continuous_record(cid)
    assert stopped['state'] == 'failed' and not stopped['cursor'].get('nextRepair')
    assert [n['key'] for n in stopped['cursor']['stoppedNeeds']] == ['bell']
    assert env.images.sent == 1 and not wb._need(eid, 'bell')['adopted_version_id']
    before = wb._need(eid, 'chain')['adopted_version_id']
    assert before and [key for key, _ in seen].count('bell') == 2
    count = len(env.codex.calls)
    monkeypatch.setattr(wb, '_continuous_finish_stages', lambda owner: False)
    assert wb.changed_continuous_runs(now=wb.clock()+600) == []
    assert len(env.codex.calls) == count and env.images.sent == 1
    assert wb.resume_continuous(cid, command_id='same')['state'] == 'failed'
    assert len(env.codex.calls) == count + 1 and env.images.sent == 1
    assert seen[-1][0] == 'bell' and seen[-1][1] != 'new-reviewer'
    assert wb.resume_continuous(cid, command_id='same')['state'] == 'failed'
    assert len(env.codex.calls) == count + 1 and env.images.sent == 1
    count = len(env.codex.calls)
    wb.save_episode_expert(eid, 'codex', 'new-reviewer')
    result = wb.resume_continuous(cid, command_id='changed')
    assert result['state'] == 'running', result['reason']
    assert len(env.codex.calls) == count + 1 and seen[-1] == ('bell', 'new-reviewer')
    assert wb._need(eid, 'chain')['adopted_version_id'] == before
    assert wb._need(eid, 'bell')['adopted_version_id'] and env.images.sent == 2
    assert env.art(eid, 'asset_design')['adopted_version_id'] == vid
