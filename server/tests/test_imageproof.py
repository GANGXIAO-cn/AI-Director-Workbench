"""07 paid dispatch is bound to the actual prompt seen by the episode expert."""
import json

from test_continuous_images import fixture
from test_continuous_wake import run_record
from workbench.executors.fake import sections


def sample(tmp_path):
    env,eid,_=fixture(tmp_path)
    wb=env.wb
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design')
    wb.initialize_asset_worksheet(eid,env.art(eid,'asset_design')['adopted_version_id'],'worksheet')
    return env,wb,cid,eid


def checks(env):
    return [json.loads(sections(call.prompt)['judgment_materials'])['imagePromptCheck']
            for call in env.codex.calls if '07 付费前逐卡核对' in call.prompt]


def test_order_matches_expert_word_for_word_even_for_legacy_adoption(tmp_path,monkeypatch):
    env,wb,cid,eid=sample(tmp_path)
    sent=[]
    submit=env.images.submit
    def capture(req):
        sent.append(req['prompt'])
        return submit(req)
    monkeypatch.setattr(env.images,'submit',capture)
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert env.images.sent==1 and len(checks(env))==1
    assert sent==[checks(env)[0]['full']]
    assert '画面无任何文字' in sent[0] and '铜制门铃' in sent[0]


def test_director_edit_before_send_replaces_only_the_unsent_order(tmp_path,monkeypatch):
    env,wb,cid,eid=sample(tmp_path)
    # Existing local repairs carry a string token, not an integer attempt counter.
    wb._image_state(cid,'bell',epoch='local:bell')
    execute=wb.execute_batch
    started=[]
    def change_once(bid):
        if not started:
            need=wb._need(eid,'bell')
            wb.set_asset_need(eid,'bell',need['revision'],'edit_prompt','change-before-send',prompt='铜铃移到右边')
        started.append(bid)
        return execute(bid)
    monkeypatch.setattr(wb,'execute_batch',change_once)
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(started)==2 and len(checks(env))==2
    assert wb.batch_view(started[0])['state']=='cancelled'
    assert env.images.sent==1 and wb.batch_view(started[1])['state']=='completed'
    assert '铜铃移到右边' in checks(env)[1]['full']
    assert len(wb._image_state(cid,'bell')['attempts'])==1


def test_same_expert_ruling_reviews_assembled_orders_without_second_call(tmp_path):
    from test_image_assess import reply
    env,eid,_=fixture(tmp_path)
    wb=env.wb
    art=env.art(eid,'asset_design')
    vid=wb.save_manual(art['id'],art['adopted_version_id'],dict(notes='本图用于开场'), 'candidate')['versionId']
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design')
    env.codex.script=[reply(dict(action='adopt',reason='已逐卡核对全文'))]
    before=len(env.codex.calls)
    wb._continuous_adopt(cid,'asset_design',vid)
    assert len(env.codex.calls)==before+1
    reviewed=json.loads(sections(env.codex.calls[-1].prompt)['judgment_materials'])['imagePromptChecks']['bell']
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert env.images.sent==1 and not checks(env)
    with env.db() as db:
        item=json.loads(db.execute('SELECT spec FROM image_batch WHERE episode_id=?',(eid,)).fetchone()[0])['items'][0]
    assert item['prompt']==reviewed['full']==item['imageProof']['full']


def test_e39_blank_same_scene_costume_and_sign_stay_separate_across_retries(tmp_path,monkeypatch):
    from test_script_image_text import _basis, _card
    from workbench import imageproof
    env,eid=_basis(tmp_path)
    wb=env.wb
    role='MILO 原体型、圆脸短毛，黄色上衣，胸前保留“MILO”。衣袖无字。'
    sign=_card('CLOSED!')
    cards=[sign,dict(sign,id='combined',imagePrompt=role+'手举木制门牌。'),
           dict(id='stand',kind='scene',title='站台',description='空景',sceneIds=['场01'],imagePrompt='公交站，站牌结构清楚。'),
           dict(id='actor',kind='scene',title='背墙',description='主角靠墙',sceneIds=['场01'],imagePrompt=role)]
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=cards),'many')
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design')
    sent=[]
    submit=env.images.submit
    def capture(req):
        sent.append(req['prompt'])
        return submit(req)
    monkeypatch.setattr(env.images,'submit',capture)
    for card in cards:
        need=wb._need(eid,card['id'])
        proof=imageproof.ensure(wb,cid,need,need['image_prompt'])
        assert not any(proof['full']==s for s in sent)
        wb._image_generate(cid,need)
    assert env.images.sent==4 and len(checks(env))==4
    assert [c['full'] for c in checks(env)]==sent
    assert '门牌（正面）只写「CLOSED!」' in sent[0] and 'MILO' not in sent[0]
    assert sent[1].startswith(role) and '门牌（正面）只写「CLOSED!」' in sent[1]
    assert '站牌和广告位留白，画面无任何文字。' in sent[2] and 'CLOSED' not in sent[2] and 'MILO' not in sent[2]
    assert sent[3].startswith(role) and 'CLOSED' not in sent[3] and '全图无字' not in sent[3]
    assert [c['imagePrompt'] for c in env.art(eid,'asset_design')['versions'][0]['content']['assets']]==[c['imagePrompt'] for c in cards]


def test_invalid_decision_never_pays_or_reasks_on_wake(tmp_path):
    import pytest
    from workbench.errors import Rejected
    env,wb,cid,eid=sample(tmp_path)
    env.codex.image_prompt_script=[lambda req:dict(action='looks-fine',reason='不明确')]*2
    for _ in range(2):
        with pytest.raises(Rejected,match='有效的专家决定'):
            wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(checks(env))==2
    assert not env.images.sent and not wb.episode_batches(eid)


def test_expert_returns_only_this_order_to_writer_then_reads_actual_revision(tmp_path):
    from test_image_assess import reply
    env,wb,cid,eid=sample(tmp_path)
    def correct(request):
        assert env.images.sent==0 and '铜制门铃' in request.prompt
        return reply(dict(prompt='铜制门铃挂在木门正中。'))(request)
    env.codex.image_prompt_script=[lambda req:dict(action='revise',reason='门铃位置与原设定不符。')]
    env.codex.script=[correct]
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(checks(env))==2 and env.images.sent==1
    assert '木门正中' in checks(env)[1]['full']
    assert wb._need(eid,'bell')['image_prompt']=='铜制门铃挂在木门正中。'


def test_role_and_clothing_must_survive_writer_revision_before_review(tmp_path):
    from test_image_assess import reply
    env,wb,cid,eid=sample(tmp_path)
    original='MILO 原体型、圆脸短毛，黄色上衣，胸前保留“MILO”。'
    need=wb._need(eid,'bell')
    wb.set_asset_need(eid,'bell',need['revision'],'edit_prompt','actor-and-bell',prompt=original+'铜铃位置靠左。')
    env.codex.image_prompt_script=[lambda req:dict(action='revise',reason='仅将门铃移到右边')]
    calls=[]
    def writer(req):
        calls.append(req)
        assert env.images.sent==0
        return reply(dict(prompt=('黄衣猫。' if len(calls)==1 else original)+'铜铃靠右。'))(req)
    env.codex.script=[writer,writer]
    wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(calls)==2 and len(checks(env))==2 and env.images.sent==1
    assert all(original in c['full'] and '黄衣猫。' not in c['full'] for c in checks(env))
    assert wb._need(eid,'bell')['image_prompt']==original+'铜铃靠右。'


def test_legacy_missing_reference_can_only_recover_actual_script_words(tmp_path):
    from test_script_image_text import _basis,_card
    from workbench.errors import Rejected
    import pytest
    env,eid=_basis(tmp_path)
    wb=env.wb
    card=_card('CLOSED!')
    references=card.pop('imageText')
    env.save_adopt(eid,'asset_design',dict(strategy='lightweight',assets=[card]),'legacy')
    cid=run_record(env,eid,stage='asset_design',progressStage='asset_design')
    env.codex.image_prompt_script=[lambda req:dict(action='revise',reason='原稿漏传了门牌字样',imageText=references)]
    wb._image_generate(cid,wb._need(eid,'sign'))
    assert len(checks(env))==2 and env.images.sent==1
    assert '门牌（正面）只写「CLOSED!」' in checks(env)[1]['full']
    assert '全图无字' not in checks(env)[1]['full']
    assert 'imageText' not in env.art(eid,'asset_design')['versions'][0]['content']['assets'][0]
    with pytest.raises(Rejected,match='英文原文'):
        from workbench import imageproof
        with env.db() as db:
            imageproof._proof(wb,db,cid,eid,card,card['imagePrompt'],'',
                              inherited=[dict(references[0],text='NOT OPEN')])


def test_bad_format_then_bad_decision_share_one_correction(tmp_path):
    import pytest
    from workbench.errors import Rejected
    from workbench.executors.base import ExecOutcome
    env,wb,cid,eid=sample(tmp_path)
    env.codex.image_prompt_script=[lambda req:ExecOutcome(ok=True,text='{'),
                                   lambda req:dict(action='unknown',reason='没有合格决定')]
    for _ in range(2):
        with pytest.raises(Rejected,match='有效的专家决定'):
            wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(checks(env))==2
    assert not env.images.sent and not wb.episode_batches(eid)


def test_partial_approval_reuses_only_the_unchanged_orders(tmp_path):
    from workbench import imageproof
    env,wb,cid,eid=sample(tmp_path)
    design=wb._continuous_version(env.art(eid,'asset_design')['adopted_version_id'])
    bell=design['assets'][0]
    door=dict(bell,id='door',title='门',imagePrompt='门为实木。')
    first=dict(id='first',content=dict(design,assets=[bell,door]))
    proofs=imageproof.for_ruling(wb,cid,eid,first,{})
    assert set(proofs)=={'bell','door'}
    verdict=dict(action='revise',assetIds=['door'],approvedPromptKeys=['bell'],reason='只补门把手。')
    imageproof.record_ruling(wb,proofs,verdict,'first','only-door')
    revised=dict(id='revised',content=dict(design,assets=[bell,dict(door,imagePrompt='实木门和铜把手。')]))
    assert set(imageproof.for_ruling(wb,cid,eid,revised,{}))=={'door'}
    assert not imageproof.for_ruling(wb,cid,eid,revised,dict(edit=dict(field='productionNoteResponses',id='N1')))
    changed=dict(bell,imagePrompt='铜铃在门内侧。')
    assert set(imageproof.for_ruling(wb,cid,eid,dict(id='changed',content=dict(design,assets=[changed,door])),{}))=={'bell','door'}
    assert env.images.sent==0


def test_two_wrong_role_rewrites_leave_original_and_send_nothing(tmp_path):
    import pytest
    from workbench.errors import Rejected
    from test_image_assess import reply
    env,wb,cid,eid=sample(tmp_path)
    original='圆脸短毛，胸前的衣服印着“MILO”。铜铃在左边。'
    wb.set_asset_need(eid,'bell',wb._need(eid,'bell')['revision'],'edit_prompt','original',prompt=original)
    env.codex.image_prompt_script=[lambda req:dict(action='revise',reason='门铃改右侧')]
    env.codex.script=[reply(dict(prompt='黄衣猫。铜铃靠右。'))]*2
    before=len(env.codex.calls)
    for _ in range(2):
        with pytest.raises(Rejected,match='逐字保留'):
            wb._image_generate(cid,wb._need(eid,'bell'))
    assert len(env.codex.calls)==before+3  # one expert decision, writer and its one correction
    assert not wb.episode_batches(eid) and env.images.sent==0
    assert wb._need(eid,'bell')['image_prompt']==original
