"""K scoped edits use actual versions, review scopes and immutable delivery files."""
import json
import pytest
from pathlib import Path
from helpers import Env, assembled_english_prompts
from test_image_assess import reply
from workbench.executors.fake import draft, directed
from workbench import promptdraft


def fixture(tmp_path,last_scene=False,scene=False):
    env=Env(tmp_path);case=env.full_episode(deliver=False);wb=env.wb;eid=case['eid']
    if scene:
        need=wb.asset_worksheet(eid)['rows'][0]
        wb.set_asset_need(eid,need['need_key'],need['revision'],'generate','scene-generate',prompt='无角色无剧情状态的便利店标准空景')
        need=wb.asset_worksheet(eid)['rows'][0]
        batch=wb.prepare_asset_batch(eid,{need['need_key']:need['revision']},command_id='scene-batch',**wb._image_options(eid,{}))
        value=wb.batch_view(batch['batchId']);wb.authorize_batches(eid,{value['id']:value['summary_hash']},'scene-auth');wb.execute_batch(value['id'])
        need=wb.asset_worksheet(eid)['rows'][0];scene_vid=need['candidates'][0]
        wb.adopt_asset_needs(eid,{need['need_key']:dict(versionId=scene_vid,revision=need['revision'])},'scene-adopt')
        case['scene']=scene_vid;case['needKey']=need['need_key']
    plan=case['plan']
    for shot in plan['shots']:
        shot.update(visibleRoles=['阿福'],propStates={})
        if scene and shot['segment'] in ('G06','G07'):shot['startAssetId']=case['scene']
        if last_scene and shot['segment']=='G07':shot['origin']=dict(scene='场01',line='阿福巡店，推门确认上锁。')
    env.save_adopt(eid,'plan',plan,'scoped-plan')
    wb.set_role_baseline(eid,'阿福',case['img']['versionId'],'柴犬阿福','identity')
    for segment in plan['segments']:wb.set_cast(eid,segment['id'],'阿福','ok',case['img']['versionId'])
    art=env.art(eid,'prompts');content=promptdraft.draft(wb,eid)
    vid=wb.save_manual(art['id'],art['adopted_version_id'],content,'readable')['versionId']
    for sid,entry in content['segments'].items():
        for ref in entry['refs']:
            vid=wb.save_shot_observation(vid,sid,ref['assetVersionId'],wb.asset_version(ref['assetVersionId'])['sha256'],ref['shots'],'柴犬阿福完整可见',{},[],command_id='observe-'+sid+'-'+ref['assetVersionId'])['versionId']
    wb.adopt(art['id'],vid,art['adopted_version_id'],'adopt-readables')
    env.review_segments(vid,[s['id'] for s in case['plan']['segments']],cid='readable')
    pub=env.art(eid,'publish');env.save_adopt(eid,'publish',wb._continuous_version(pub['adopted_version_id']),'publish-rechecked')
    assert not wb.delivery_problems(eid,'full')[0]
    case['prompts']=vid;case['delivery']=wb.deliver(eid,'full','original')
    with env.db() as db:
        case['initialDeliveries']=db.execute('SELECT count(*) FROM delivery WHERE episode_id=?',(eid,)).fetchone()[0]
    return env,case


def test_K_T2_question_does_not_change_versions_or_register_decision(tmp_path,monkeypatch):
    env,case=fixture(tmp_path);wb=env.wb;eid=case['eid']
    before=[a['adopted_version_id'] for a in wb.episode_view(eid)['artifacts']]
    original_context=wb._fix_context
    def context(episode):
        value=original_context(episode)
        value['adopted']['prompts']['content']['productionNoteResponses']=[dict(id='P01',reportVersionId='private-report-binding',owner='prompts',status='applied',whereIds=['G07'],reason='保留反应')]
        return value
    monkeypatch.setattr(wb,'_fix_context',context)
    def answer(req):
        assert 'private-report-binding' not in req.prompt
        assert '保留反应' in req.prompt
        return reply(dict(kind='discussion',earliestStage=None,instruction='这里用冷淡反应形成反差。',segments=[],reason='用户询问原因'))(req)
    env.codex.script=[answer]
    result=wb.fix_after_delivery(eid,'为什么结尾这样处理？','question')
    assert result['state']=='done' and '冷淡反应' in result['reason']
    assert [a['adopted_version_id'] for a in wb.episode_view(eid)['artifacts']]==before
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM director_decision WHERE episode_id=?',(eid,)).fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM delivery WHERE episode_id=?',(eid,)).fetchone()[0]==case['initialDeliveries']


@pytest.mark.parametrize('hold',[False,True])
def test_K_T1_K_T3_prompt_change_preserves_other_segments_scoped_decision_and_old_delivery(tmp_path,hold):
    env,case=fixture(tmp_path);wb=env.wb;eid=case['eid'];original=wb._continuous_version(case['prompts'])
    previous=wb.prompt_review_status(case['prompts']);oldbytes=Path(case['delivery']['html']).read_bytes()
    text='结尾让阿福更冷淡'
    task=dict(type='prompt',segments=['G07'],needKeys=[],scenes=[],instruction=text,reason='只调整末段反应')
    def rewrite(req):
        content=wb._continuous_version(case['prompts']);content['segments']['G07']['txt']+='\n阿福冷淡地看了一眼。'
        # Try to change another segment too: deterministic merging must preserve it.
        content['segments']['G01']['txt']+='\n不应保留的改写。'
        with env.db() as db:code=db.execute('SELECT code FROM director_decision WHERE episode_id=? ORDER BY rowid DESC',(eid,)).fetchone()[0]
        return draft(req,segments=json.dumps(content['segments']),decisionNotes=json.dumps([dict(decision=code,status='applied',where='G07',quote='阿福冷淡地看了一眼。')]))
    def correct(req):
        assert '仅提交本段 G07' in req.prompt
        quote='The dog gives a cold glance.'
        with env.db() as db:
            code=db.execute('SELECT code FROM director_decision WHERE episode_id=? ORDER BY rowid DESC',(eid,)).fetchone()[0]
        from workbench.executors.fake import official_segment_text, sections
        shots=json.loads(sections(req.prompt)['plan_layout'])['shots']
        return draft(req,segments=json.dumps({'G07':dict(txt=official_segment_text(shots,quote),sound={})}),
                     decisionNotes=json.dumps([dict(decision=code,status='applied',where='G07',quote=quote)]))
    env.codex.script=[reply(dict(kind='change',earliestStage='prompts',instruction=text,segments=['G07'],reason='结尾反应')),reply([task]),rewrite,correct,reply(dict(needsRevision=False,reason='本次只改反应，发布与配乐仍适用',quote='First Night Shift'))]
    if hold:
        from workbench.db import transaction
        with transaction(wb.db_path) as db:
            db.execute('UPDATE expert_rule_item SET number=8 WHERE ref=?',(case['prompts'],))
        env.codex.rule_verdict=lambda req:pytest.fail('不得询问旧版号是否暂停')
    result=wb.fix_after_delivery(eid,text,'change')
    if hold:
        assert max(v['display_no'] for v in env.art(eid,'prompts')['versions'])==9
    assert result['state']=='done',result['reason']
    assert result['mode']=='fix' and result['choice'] is None
    final=env.art(eid,'prompts')['adopted_version_id'];content=wb._continuous_version(final)
    assert content['segments']['G07']!=original['segments']['G07']
    assert all(content['segments'][s]==original['segments'][s] for s in original['segments'] if s!='G07')
    status=wb.prompt_review_status(final)
    assert status['G01']['coldRead']['reviewId']==previous['G01']['coldRead']['reviewId']
    assert status['G01']['comparison']['reviewId']==previous['G01']['comparison']['reviewId']
    with env.db() as db:
        decision=db.execute('SELECT * FROM director_decision WHERE episode_id=?',(eid,)).fetchone()
        assert decision['text']==text and decision['scope_kind']=='scenes' and json.loads(decision['scope_value'])==['场02']
        assert db.execute('SELECT count(*) FROM delivery WHERE episode_id=?',(eid,)).fetchone()[0]==case['initialDeliveries']+1
    assert Path(case['delivery']['html']).read_bytes()==oldbytes
    new=wb.delivery_view(result['cursor']['deliveryId']);assert new['revision']==wb.delivery_view(case['delivery']['deliveryId'])['revision']+1
    assert '本次修改' in Path(new['html']).read_text() and text in Path(new['html']).read_text()


def notes(env,eid,where,quote):
    with env.db() as db:codes=[r[0] for r in db.execute('SELECT code FROM director_decision WHERE episode_id=?',(eid,))]
    return [dict(decision=code,status='applied',where=where,quote=quote) for code in codes]


def scripted_fields(req,content):
    return draft(req,**{k:json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else v for k,v in content.items() if v!=''})


def test_K_T7_other_adjusts_only_the_named_plan_segment(tmp_path):
    import re
    from test_image_assess import assessment
    env,case=fixture(tmp_path);wb=env.wb;eid=case['eid'];old=wb._continuous_version(case['prompts']);oldplan=case['plan']
    task=dict(type='other',segments=['G05'],needKeys=[],scenes=[],stages=['plan'],targets=['G05'],instruction='第五段动作更紧凑',reason='调整该段表演节奏')
    def execute(req):
        if req.purpose=='delivery_check':
            from workbench.decisions import _text_fields
            material=json.loads(req.prompt.split('\n')[-1])
            quote=next(t for t in _text_fields(material['current']) if t.strip())
            return dict(action='keep',segment='',quote=quote,reason='本次只修改导演点名的稿件，交付结构与段号完整')
        if req.kind=='review' or '退回写稿人' in req.prompt or '交付核验需要修改正文' in req.prompt:return directed(req,'codex')
        manifest=wb.run_manifest(req.run_id)['manifest'];stage=manifest['stage']
        if req.purpose=='image_assess':
            ids=[re.search(r'候选-([a-f0-9-]+)',p.name)[1] for p in req.images if '候选-' in p.name]
            return reply([assessment(i,props={},observation='柴犬阿福可见') for i in ids])(req)
        if '核对当前上游变化' in req.prompt:return reply(dict(needsRevision=False,reason='发布与音乐不受动作微调影响',quote='First Night Shift'))(req)
        if stage=='publish':return scripted_fields(req,wb._continuous_version(env.art(eid,'publish')['adopted_version_id']))
        if stage=='plan':
            content=json.loads(json.dumps(oldplan))
            for shot in content['shots']:
                if shot['segment']=='G05':shot['action']='阿福更紧凑地推回抽屉，'+('先伸手' if shot['id']=='S11' else '随后停手')
            content['decisionNotes']=notes(env,eid,'G05','阿福更紧凑地推回抽屉')
        else:
            content=assembled_english_prompts(req);content['segments']['G05']['txt']+='\nAfu immediately pushes the drawer closed.'
            content['decisionNotes']=notes(env,eid,'G05','Afu immediately pushes the drawer closed.')
        return scripted_fields(req,content)
    env.codex.script=[reply(dict(kind='change',earliestStage='plan',instruction=task['instruction'],segments=['G05'],reason=task['reason'])),reply([task]),*([execute]*25)]
    result=wb.fix_after_delivery(eid,task['instruction'],'other')
    assert result['state']=='done',result['reason']
    plan=wb._continuous_version(env.art(eid,'plan')['adopted_version_id'])
    assert all(s in plan['shots'] for s in oldplan['shots'] if s['segment']!='G05')
    content=wb._continuous_version(env.art(eid,'prompts')['adopted_version_id'])
    assert content==old and env.art(eid,'prompts')['adopted_version_id']==case['prompts']
    assert all(content['segments'][sid]==entry for sid,entry in old['segments'].items() if sid!='G05')


def test_K_T6_story_fixes_one_scene_and_keeps_adopted_prompts(tmp_path):
    import re
    from test_image_assess import assessment
    env,case=fixture(tmp_path,last_scene=True);wb=env.wb;eid=case['eid'];old=wb._continuous_version(case['prompts'])
    original_script=wb._continuous_version(env.art(eid,'script')['adopted_version_id'])
    task=dict(type='story',segments=[],needKeys=[],scenes=['场01'],instruction='第一场先确认钥匙再锁门',reason='修正第一场钥匙因果')
    def execute(req):
        if req.purpose=='delivery_check':
            from workbench.decisions import _text_fields
            material=json.loads(req.prompt.split('\n')[-1])
            quote=next(t for t in _text_fields(material['current']) if t.strip())
            return dict(action='keep',segment='',quote=quote,reason='本次只修改导演点名的稿件，交付结构与段号完整')
        if req.kind=='review' or '退回写稿人' in req.prompt or '交付核验需要修改正文' in req.prompt:return directed(req,'codex')
        stage=wb.run_manifest(req.run_id)['manifest']['stage']
        if req.purpose=='image_assess':
            ids=[re.search(r'候选-([a-f0-9-]+)',p.name)[1] for p in req.images if '候选-' in p.name]
            return reply([assessment(i,props={},observation='柴犬阿福可见') for i in ids])(req)
        if '哪些采用图片必须随之改变' in req.prompt:return reply(dict(needKeys=[],reason='角色身份图仍适用，不需新图'))(req)
        if '核对当前上游变化' in req.prompt:
            quote='First Night Shift' if stage=='publish' else '便利店内景'
            return reply(dict(needsRevision=False,reason='已有静态场景和音乐仍适用',quote=quote))(req)
        if stage=='publish':return scripted_fields(req,wb._continuous_version(env.art(eid,'publish')['adopted_version_id']))
        if stage=='script':
            content=json.loads(json.dumps(original_script));content['scenes'][0]['action']='阿福先确认钥匙再锁门。';where='场01';quote='阿福先确认钥匙再锁门。'
        elif stage=='plan':
            content=json.loads(json.dumps(case['plan']))
            for shot in content['shots']:
                if shot['segment']=='G07':shot.update(action='阿福先确认钥匙再锁门。'+('点头' if shot['id']=='S15' else '退开'),origin=dict(scene='场01',line='阿福先确认钥匙再锁门。'))
            where='G07';quote='阿福先确认钥匙再锁门。'
        else:
            content=assembled_english_prompts(req);where='G07';quote='Afu checks the key before locking the door.'
            content['segments']['G07']['txt']+='\n'+quote
        content['decisionNotes']=notes(env,eid,where,quote)
        return scripted_fields(req,content)
    env.codex.script=[reply(dict(kind='change',earliestStage='script',instruction=task['instruction'],segments=['G07'],reason=task['reason'])),reply([task]),*([execute]*30)]
    result=wb.fix_after_delivery(eid,task['instruction'],'story-fix')
    assert result['state']=='done',result['reason']
    script=wb._continuous_version(env.art(eid,'script')['adopted_version_id'])
    assert script['scenes'][1]==original_script['scenes'][1]
    content=wb._continuous_version(env.art(eid,'prompts')['adopted_version_id'])
    assert all(content['segments'][sid]==entry for sid,entry in old['segments'].items() if sid!='G07')
    assert content==old and env.art(eid,'prompts')['adopted_version_id']==case['prompts']
    assert script['scenes'][0]['action']=='阿福先确认钥匙再锁门。'


@pytest.mark.parametrize("new_scene,pause",[(False,False),(True,False),(True,True)])
def test_K_T5_continuity_uses_common_scene_preserves_script_and_other_segments(tmp_path,new_scene,pause,monkeypatch):
    import re
    from test_image_assess import assessment
    env,case=fixture(tmp_path,scene=True);wb=env.wb;eid=case['eid'];old=wb._continuous_version(case['prompts'])
    script=env.art(eid,'script')['adopted_version_id'];task=dict(type='continuity',segments=['G06','G07'],needKeys=[],scenes=[],instruction='第六段和第七段桌子位置对不上',reason='统一窗边桌子和相邻段接点')
    def execute(req):
        if req.kind=='review' or '退回写稿人' in req.prompt or '交付核验需要修改正文' in req.prompt:return directed(req,'codex')
        if req.purpose=='image_assess':
            ids=[re.search(r'候选-([a-f0-9-]+)',p.name)[1] for p in req.images if '候选-' in p.name]
            return reply([assessment(i,props={},observation='实际原图可见便利店，角色图为柴犬阿福') for i in ids])(req)
        if '按本次连续性反馈和两段既有绑定' in req.prompt:
            assert not req.images  # continuity edits inherit the existing references
            return reply(dict(explanation='前段桌子在窗边，后段写在门口；统一为窗边。',sceneVersionId=None if new_scene else case['scene'],newSceneInstruction='无角色、无剧情状态，桌子在窗边的便利店空景' if new_scene else '',stateNeedKeys=[]))(req)
        if '核对当前上游变化' in req.prompt:
            from workbench.decisions import _text_fields
            stage=wb.run_manifest(req.run_id)['manifest']['stage']
            quote=next(t for t in _text_fields(wb._continuous_version(env.art(eid,stage)['adopted_version_id'])) if t.strip())
            return reply(dict(needsRevision=False,reason='本阶段保留，空间引用已在这两段提示词更新',quote=quote))(req)
        if wb.run_manifest(req.run_id)['manifest']['stage']=='asset_design':
            content=wb._continuous_version(env.art(eid,'asset_design')['adopted_version_id'])
            content['assets'].append(dict(id='common-room',kind='scene',title='统一标准空景',description='桌子始终在窗边',imagePrompt='无角色便利店空景，桌子始终在窗边',sceneIds=['场02'],dependsOn=[],keyVisual=False))
            content['decisionNotes']=notes(env,eid,'场02','桌子始终在窗边')
            return scripted_fields(req,content)
        content=assembled_english_prompts(req)
        sid,=content['segments']
        assert sid in ('G06','G07')
        content['segments'][sid]['txt']+='\nThe table stays beside the window.'
        content['decisionNotes']=notes(env,eid,sid,'The table stays beside the window.')
        return scripted_fields(req,content)
    env.codex.script=[reply(dict(kind='change',earliestStage='prompts',instruction=task['instruction'],segments=task['segments'],reason=task['reason'])),reply([task]),*([execute]*20)]
    if pause:
        mark=wb.mark_image
        def pause_after_binding(*args,**kwargs):
            value=mark(*args,**kwargs)
            if ':continuity-bind:' in kwargs.get('command_id',''):
                wb.pause_continuous(wb.continuous_view(eid)['run']['id'])
            return value
        monkeypatch.setattr(wb,'mark_image',pause_after_binding)
    result=wb.fix_after_delivery(eid,task['instruction'],'continuity')
    if pause:
        assert result['state']=='paused',result['reason']
        before=[b['id'] for b in wb.episode_batches(eid)]
        monkeypatch.setattr(wb,'mark_image',mark)
        result=wb.resume_continuous(result['id'],'resume-continuity')
        assert [b['id'] for b in wb.episode_batches(eid)]==before
    assert result['state']=='done',result['reason']
    assert env.art(eid,'script')['adopted_version_id']==script
    content=wb._continuous_version(env.art(eid,'prompts')['adopted_version_id'])
    scene=wb._need(eid,'common-room')['adopted_version_id'] if new_scene else case['scene']
    assert all(any(r['assetVersionId']==scene for r in content['segments'][sid]['refs']) for sid in task['segments'])
    assert all(content['segments'][sid]==entry for sid,entry in old['segments'].items() if sid not in task['segments'])
    html=Path(wb.delivery_view(result['cursor']['deliveryId'])['html']).read_text()
    assert 'G06' in html and 'G07' in html and '本次修改' in html and task['reason'] in html


def test_K_T4_packaged_prompt_and_image_edits_preserve_old_outputs(tmp_path):
    import re
    from test_image_assess import assessment
    env,case=fixture(tmp_path,scene=True);wb=env.wb;eid=case['eid'];old=wb._continuous_version(case['prompts']);old_reviews=wb.prompt_review_status(case['prompts'])
    packaged=wb.package(case['delivery']['deliveryId'],list(old['segments']),'old-package')
    old_zip=Path(packaged['path']).read_bytes();old_html=Path(case['delivery']['html']).read_bytes()
    text='第三段提示词不合格，末两段的场景图也不合格'
    tasks=[dict(type='prompt',segments=['G03'],needKeys=[],scenes=[],instruction='修改第三段提示词',reason='第三段动作更明确'),dict(type='image',segments=[],needKeys=[case['needKey']],scenes=[],instruction='末两段换新场景图',reason='换符合用途的场景图')]
    def execute(req):
        if req.kind=='review' or '退回写稿人' in req.prompt or '交付核验需要修改正文' in req.prompt:return directed(req,'codex')
        manifest=wb.run_manifest(req.run_id)['manifest']
        stage=manifest['stage']
        if manifest.get('judgmentKind')=='选图决定':return directed(req,'codex')
        if manifest.get('judgmentKind')=='采用素材逐段选图':
            from workbench.executors.fake import sections
            from workbench.worksheetrefs import fallback_shots
            material=json.loads(sections(req.prompt)['judgment_materials'])
            return reply(dict(segments={r['segment']:fallback_shots(r['candidates'],r['shots'])[:r['limit']] for r in material['segments']}))(req)
        if manifest.get('judgmentKind')=='image_prompt_revision':
            return reply(dict(prompt='空便利店内货架排列整齐，门口和两侧走道清晰可见。'))(req)
        if req.purpose=='image_assess':
            ids=[re.search(r'候选-([a-f0-9-]+)',p.name)[1] for p in req.images if '候选-' in p.name]
            return reply([assessment(i,props={},observation='实际原图清晰支持该段场景') for i in ids])(req)
        if '核对当前上游变化' in req.prompt:
            return reply(dict(needsRevision=False,reason='本阶段正文仍适用',quote='First Night Shift' if stage=='publish' else '动作 1'))(req)
        if stage=='publish':return scripted_fields(req,wb._continuous_version(env.art(eid,'publish')['adopted_version_id']))
        if stage=='asset_design':
            content=wb._continuous_version(env.art(eid,stage)['adopted_version_id']);content['assets'][0]['imagePrompt']='新场景：空间清晰的空便利店'
            content['decisionNotes']=notes(env,eid,'场02','新场景：空间清晰的空便利店')
        elif stage=='plan':
            content=wb._continuous_version(env.art(eid,stage)['adopted_version_id']);new=wb._need(eid,case['needKey'])['adopted_version_id']
            for shot in content['shots']:
                if shot.get('startAssetId')==case['scene']:shot['startAssetId']=new
            from workbench.executors.fake import sections
            batch = json.loads(sections(req.prompt)['plan_batch'])
            ids = {s['id'] for s in batch['segments']}
            content['segments'] = [s for s in content['segments'] if s['id'] in ids]
            content['shots'] = [s for s in content['shots'] if s['segment'] in ids]
            content['decisionNotes']=notes(env,eid,'、'.join(sorted(ids)),new)
        else:
            content=assembled_english_prompts(req)
            sid,=content['segments']
            assert sid in ('G03','G06','G07')
            content['segments'][sid]['txt']+='\nAfu enters the new room.'
            content['decisionNotes']=notes(env,eid,sid,'Afu enters the new room.')
        return scripted_fields(req,content)
    env.codex.script=[reply(dict(kind='change',earliestStage='asset_design',instruction=text,segments=['G03','G06','G07'],reason='两项定点修改')),reply(tasks),*([execute]*45)]
    result=wb.fix_after_delivery(eid,text,'packaged-fix')
    assert result['state']=='done',result['reason']
    final=env.art(eid,'prompts')['adopted_version_id'];content=wb._continuous_version(final);new=wb._need(eid,case['needKey'])['adopted_version_id']
    assert new!=case['scene']
    assert all(any(r['assetVersionId']==new for r in content['segments'][s]['refs']) for s in ('G06','G07'))
    assert content['segments']['G03']!=old['segments']['G03']
    assert all(content['segments'][s]==old['segments'][s] for s in ('G01','G02','G04','G05'))
    current=wb.prompt_review_status(final)
    assert current['G01']['coldRead']['reviewId']==old_reviews['G01']['coldRead']['reviewId']
    # The comparison includes the adopted storyboard references. A replacement
    # changes that basis even when the segment text and its cold read stay valid.
    assert old_reviews['G01']['comparison']['state']=='passed'
    assert current['G01']['comparison']['state']=='needed'
    assert wb.adoption_gate(final)['review'] is None
    assert Path(packaged['path']).read_bytes()==old_zip and Path(case['delivery']['html']).read_bytes()==old_html
    assert wb.delivery_view(result['cursor']['deliveryId'])['revision']==wb.delivery_view(case['delivery']['deliveryId'])['revision']+1


def grouped_delivery(c):
    wb,env,eid=c.wb,c.env,c.eid
    art=env.art(eid,"prompts")
    wb.adopt(art["id"],c.base,None,"prompt-adopt",and_continue=True)
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu checks the till.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi",suno_exclude="vocals",
        cues=[dict(at="00:10.000",action="压低")]))
    assert not wb.delivery_problems(eid,"full")[0]
    return wb.deliver(eid,"full","old-package")


@pytest.mark.parametrize("numbers,split",[((5,),False),((6,),False),((2,),False),
                                         ((5,6),False),((5,6),True)])
def test_director_fix_maps_sources_through_final_merge(tmp_path,monkeypatch,numbers,split):
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    from workbench.executors.fake import sections
    c=grouped_prompt_case(tmp_path,monkeypatch)
    old=grouped_delivery(c)
    before=Path(old["html"]).read_bytes()
    sid=c.ids[0] if numbers==(2,) else c.sid
    keys=[c.ids[n-1] for n in numbers]
    text="只改"+"和".join("原拍摄段 "+k for k in keys)+"的敲键动作"
    task=dict(type="prompt",segments=keys,needKeys=[],scenes=[],instruction=text,reason="局部改动作")
    packets=[]
    def fix(req):
        packets.append(req)
        return ExecOutcome(True,text=json.dumps(dict(edits=edits)))
    edits=[dict(before=f"The dog taps key {k}.",after=f"He touches key {k}.") for k in
           [{2:3,5:9,6:15}[n] for n in numbers]]
    tasks=[dict(task,segments=[key]) for key in keys] if split else [task]
    c.env.codex.script=[reply(dict(kind="change",earliestStage="prompts",instruction=text,
                                   segments=keys,reason="局部动作")),reply(tasks),fix,
                        reply(dict(needsRevision=False,reason="文案不变",quote="First Night Shift"))]
    result=c.wb.fix_after_delivery(c.eid,text,"director-action")
    assert result["state"]=="done",result["reason"]
    assert len(packets)==1
    assert list(json.loads(sections(packets[0].prompt)["prompt_scaffold"]))==[sid]
    new=c.env.art(c.eid,"prompts")["adopted_version_id"]
    content=c.wb._continuous_version(new)
    for k,v in c.initial["content"]["segments"].items():
        expected=v["txt"]
        if k==sid:
            for patch in edits:
                assert patch["before"] in expected
                expected=expected.replace(patch["before"],patch["after"])
        assert content["segments"][k]["txt"]==expected
        assert content["segments"][k]["refs"]==v["refs"]
    assert Path(old["html"]).read_bytes()==before
    did=result["cursor"]["deliveryId"]
    assert did!=old["deliveryId"] and c.wb.verify_delivery(did)["ok"]
    assert c.wb.delivery_view(did)["versions"]["prompts"]==new


@pytest.mark.parametrize("mode",["reference","notes","paused"])
def test_director_fix_keeps_target_after_collection_and_pause(tmp_path,monkeypatch,mode):
    from test_video_groups import grouped_prompt_case
    from workbench.executors.base import ExecOutcome
    from workbench.executors.fake import sections
    c=grouped_prompt_case(tmp_path,monkeypatch)
    wb=c.wb
    old=grouped_delivery(c)
    before=Path(old["html"]).read_bytes()
    text,keys={
        "reference":("参考第一段，只改第二段",[c.ids[0],c.sid]),
        "notes":("只改原拍摄段 06 的备注",[c.ids[5]]),
        "paused":("只改原拍摄段 06 的敲键动作",[c.ids[5]]),
    }[mode]
    task=dict(type="prompt",segments=keys,needKeys=[],scenes=[],instruction=text,reason="只改指定位置")
    packets=[]
    old_doc=c.initial["content"]
    patch=dict(before="The dog taps key 15.",after="He presses key 15.")
    def write(req):
        packets.append(req)
        if mode=="notes":
            return ExecOutcome(True,text="确认草帽放在桌上。")
        if mode=="paused":
            return ExecOutcome(True,text=json.dumps(dict(edits=[patch])))
        response=c.writer(req)
        return ExecOutcome(True,text=response.text.replace(patch["before"],patch["after"]))
    c.env.codex.script=[reply(dict(kind="change",earliestStage="prompts",instruction=text,
                                   segments=keys,reason="明确要求修改")),reply([task]),write,
                        reply(dict(needsRevision=False,reason="文案不变",quote="First Night Shift"))]
    if mode=="paused":
        original=wb._continuous_create
        def stop_after_receipt(cid,stage,*args,**kwargs):
            job=original(cid,stage,*args,**kwargs)
            if stage=="prompts" and kwargs.get("prompt_segments"):
                wb.pause_continuous(cid)
            return job
        monkeypatch.setattr(wb,"_continuous_create",stop_after_receipt)
    result=wb.fix_after_delivery(c.eid,text,"director-"+mode)
    if mode=="paused":
        assert result["state"]=="paused" and len(packets)==1
        assert not wb.restart_continuous_runs() and len(packets)==1
        monkeypatch.setattr(wb,"_continuous_create",original)
        result=wb.resume_continuous(result["id"],command_id="finish-existing")
    assert result["state"]=="done",result["reason"]
    assert len(packets)==1
    assert list(json.loads(sections(packets[0].prompt)["prompt_scaffold"]))==[c.sid]
    new=c.env.art(c.eid,"prompts")["adopted_version_id"]
    doc=wb._continuous_version(new)
    if mode=="notes":
        assert not packets[0].images and "交 edits 数组" not in packets[0].prompt
        assert doc==dict(old_doc,notes="确认草帽放在桌上。")
    else:
        assert doc["segments"][c.sid]["txt"]==old_doc["segments"][c.sid]["txt"].replace(
            patch["before"],patch["after"])
        assert doc["segments"][c.ids[0]]==old_doc["segments"][c.ids[0]]
    did=result["cursor"]["deliveryId"]
    assert did!=old["deliveryId"] and wb.verify_delivery(did)["ok"]
    assert wb.delivery_view(did)["versions"]["prompts"]==new!=c.base
    assert Path(old["html"]).read_bytes()==before and len(packets)==1
