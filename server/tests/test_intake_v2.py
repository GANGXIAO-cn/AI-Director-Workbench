"""Offline tests at the raw transport and actual workflow boundaries."""
import json
from pathlib import Path
from dataclasses import replace

import httpx
import pytest
from test_chat_api_receipts import api, mock_transport
from test_responses_api import official, request, response
from test_continuous_finishing import finishing_fixture
from test_image_assess import reply
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.executors import cli, responses_api
from workbench.executors.base import ExecOutcome

BODY = '原文 "hello"\n\n```json\n{"reply":"额度"}\n```\n'


def plain(tmp_path):
    req = request(tmp_path)
    req.schema = None
    req.reply_format = 'text-v2'
    return req


@pytest.mark.parametrize('channel', ['codex', 'agy', 'acp'])
def test_cli_body(tmp_path, monkeypatch, channel):
    req = plain(tmp_path)
    req.independent_review = channel == 'acp'
    if channel == 'codex':
        executor = cli.CodexExecutor()
        out = '\n'.join(map(json.dumps, [dict(type='item.completed', item=dict(type='agent_message', text=BODY)),
                                         dict(type='turn.completed')]))
    else:
        executor = cli.AntigravityExecutor()
        out = json.dumps(dict(status='SUCCESS', response=BODY))

    monkeypatch.setattr(executor, 'binary', lambda: Path('/offline'))
    monkeypatch.setattr(cli, 'invoke', lambda *a, **kw: (0, out, ''))
    result = executor.start(req)
    assert result.ok and result.text == BODY and result.structured is None


def test_background_body(tmp_path, official, monkeypatch):
    req = plain(tmp_path)
    calls = []

    def handler(r):
        calls.append(r.method)
        return httpx.Response(200, json=response(text=BODY))

    mock_transport(monkeypatch, handler)
    out = official.start(req)
    assert out.ok and out.text == BODY
    saved = json.loads((req.workdir/'api-dispatch-1.json').read_bytes())
    assert saved['replyFormat'] == 'text-v2'
    saved.update(state='submitted', responseStatus='queued')
    out = responses_api.retrieve_background(request(tmp_path), saved, 'offline')
    assert out.ok and out.text == BODY and calls == ['POST', 'GET']


def test_compatible_body(tmp_path, api, monkeypatch):
    req = plain(tmp_path)
    mock_transport(monkeypatch, lambda r: httpx.Response(200, json=dict(
        choices=[dict(message=dict(content=BODY), finish_reason='stop')])))
    result = api[1].start(req)
    assert result.ok and result.text == BODY


def test_gemini_body(tmp_path, monkeypatch):
    from workbench import gemini
    monkeypatch.setattr(gemini, 'generate', lambda *a: [dict(text=BODY)])
    result = gemini.execute(None, {}, '', plain(tmp_path))
    assert result.ok and result.text == BODY


@pytest.mark.parametrize('first_format', [False, True])
def test_judgment_shared_allowance(tmp_path, first_format):
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb = env.wb
    wb.save_episode_expert(case['eid'], 'codex')
    env.codex.script = [
        (lambda req: ExecOutcome(False, error_class='schema', diagnostic='invalid object')) if first_format else reply({'bad':1}),
        reply({'bad':2}), reply({'good':True})]
    before = len(env.codex.calls)

    def judge():
        return wb._continuous_bounded_json(cid, 'test', 'one', 'check', {},
            lambda value: [] if value.get('good') else [str(value.get('bad'))])

    with pytest.raises(Halt):
        judge()
    assert len(env.codex.calls) == before + 2
    with transaction(wb.db_path) as db:
        db.execute("UPDATE continuous_run SET state='running',reason=NULL WHERE id=?", (cid,))
    wb._continuous_cursor(cid, wakeCounts={'auto':1})
    with pytest.raises(Halt):
        judge()
    assert len(env.codex.calls) == before + 2

from helpers import Env
from test_image_assess import fixture as image_fixture


def test_plain_chat(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    env.codex.script = [lambda req: ExecOutcome(True, text=BODY)]
    job = wb.send_free_chat(pid, '展示 JSON', 'codex')
    wb.execute_free_chat(job['turnId'], job['attemptId'])
    with env.db() as db:
        assert db.execute("SELECT reply FROM free_turn WHERE id=?", (job['turnId'],)).fetchone()[0] == BODY
        assert not db.execute('SELECT 1 FROM finecut_edit').fetchone()
    assert env.codex.calls[-1].reply_format == 'text-v2'


def test_plain_cold(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode(plan={"create":{"provider":"codex"},"review":{"provider":"antigravity"}})
    env.adopt_story(eid)
    env.script(eid)
    skipped = wb.episode_view(eid)["skippedStages"].get("stress")
    if skipped:
        wb.set_optional_stage(eid,"stress",False,expected_reason=skipped)
    env.ag.cold_read_script = [lambda req: ExecOutcome(True,text=BODY)]
    job = wb.create_task(eid,"stress","审查本集剧本")
    env.drain(job["runId"])
    assert env.art(eid,"stress")["versions"][-1]["content"]["retelling"] == BODY
    assert len([r for r in env.ag.calls if r.purpose == "stress_cold_read"]) == 1


def test_plain_observation(tmp_path):
    env,eid,vid=image_fixture(tmp_path)
    with transaction(env.wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='bell'",(vid,eid))
    raw='{"kind":"discussion","changes":[],"reply":"铜制门铃\n不能判断声音。","observation":"门铃在门上"}'.replace('\\n','\n')
    env.codex.script=[lambda req:ExecOutcome(True,text=raw)]
    item,=env.wb.assess_images(eid,[vid],"obs-only-1",need_key="bell",context=dict(observationOnly=True))
    assert item['verdict']=='observation'
    assert item['observation']=="铜制门铃\n不能判断声音。\n\n门铃在门上"
    assert env.codex.calls[-1].reply_format == 'text-v2'


def test_shared_card_swap(tmp_path):
    from workbench.errors import Conflict
    from workbench.db import new_id
    env,eid,vid=image_fixture(tmp_path)
    wb=env.wb
    with transaction(wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='bell'",(vid,eid))
        card=dict(db.execute("SELECT * FROM asset_need WHERE episode_id=? AND need_key='bell'",(eid,)).fetchone())
        card.update(id=new_id(),need_key='second',description='远景用途')
        db.execute("INSERT INTO asset_need ("+','.join(card)+") VALUES ("+','.join('?' for k in card)+")",list(card.values()))
    env.codex.script=[lambda r:ExecOutcome(True,text='门铃远景'),lambda r:ExecOutcome(True,text='门铃近景')]
    wb.assess_images(eid,[vid],"far",need_key="second",context=dict(observationOnly=True))
    job=wb.prepare_image_assess(eid,[vid],"near",need_key="bell",context=dict(observationOnly=True))
    wb.execute_run(job["runId"])
    with transaction(wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=NULL WHERE episode_id=? AND need_key='bell'",(eid,))
    with pytest.raises(Conflict):
        wb.finish_image_assess(job["runId"])
    assert not wb.image_assessments(eid,'bell')
    assert [r['body']['observation'] for r in wb.image_assessments(eid,'second')]==['门铃远景']


def test_direct_segment(tmp_path):
    from test_segmentwriting import segment_text
    env, case, _, _ = finishing_fixture(tmp_path,through_plan=True)
    job = env.wb.create_task(case["eid"], "prompts","逐段写作",prompt_images=False,executor={"create":{"provider":"codex"}})
    texts=[]
    def write(req):
        text=segment_text(req,"Footsteps approach.").replace('Footsteps.','Leaves rustle.\nThe cup taps wood.')
        texts.append(text)
        return ExecOutcome(True,text=text+'\n\n【工作台备注】\n别提前剪。')
    env.codex.script=[write,write]
    env.drain(job['runId'])
    version,=env.art(case['eid'],'prompts')['versions']
    assert len(texts)==2
    for seg,text in zip(version['content']['segments'].values(),texts):
        assert seg['txt']==text
        assert seg['sound']['ambience']==['Leaves rustle.\nThe cup taps wood.']
        assert not seg['sound']['bgm'] and not seg['sound']['silent']
    assert '别提前剪。' in version['content']['notes']


def test_permitted_sentence():
    from workbench.segmentintake import edit_shot
    base='subject_definitions: An actor.\ndetailed_description:\n[Shot 1] Step. Sit.\n[Shot 2] Look.\noverall_soundscape: Wind.'
    shots=[dict(id='A',txtAnchor='Step.'),dict(id='B',continuation='same',txtAnchor='Sit.'),dict(id='C')]
    assert edit_shot(base,shots,['B'],[dict(before='Sit.',after='Wait.')])==base.replace('Sit.','Wait.')
    for original in ['Step.', 'Look.', 'Step. Sit.','Wind.']:
        with pytest.raises(ValueError):
            edit_shot(base,shots,['B'],[dict(before=original,after='Wait.')])


def test_explicit_sounds_and_dialogue():
    from workbench.segmentintake import document, sound_for
    body='subject_definitions:\nA bell.\noverall_soundscape:\nWind. Ding.\nnon_diegetic_music:\nPiano.'
    value=document(body+'\n【声音明细】\n环境声：\n- Wind.\n- Ding.\n对白：No.\n【工作台备注】\n慢半拍。','G')
    entry=value['segments']['G']
    assert entry['txt']==body
    sound=sound_for(body,entry['sound'],dict(bgm=False,silent=False,dialogue=['等一下！']))
    assert sound==dict(bgm=True,silent=False,dialogue=['等一下！'],ambience=['Wind.','Ding.'])
    assert sound_for(body,{}, {},dict(silent=True))==dict(silent=True)


def test_segment_resume_after_receipt(tmp_path,monkeypatch):
    from test_segmentwriting import segment_text
    from workbench import intake
    env, case, _, _ = finishing_fixture(tmp_path,through_plan=True)
    wb=env.wb
    job=wb.create_task(case["eid"],"prompts","逐段写作",prompt_images=False,executor={"create":{"provider":"codex"}})
    calls=[]
    def write(req):
        calls.append(req.workdir.parent.name)
        return ExecOutcome(True,text=segment_text(req,"The cat approaches."))
    env.codex.script=[write,write]
    save=intake.save
    def interrupt(req,res):
        save(req,res)
        if len(calls)==2:
            raise OSError('模拟收稿后中断')
    monkeypatch.setattr(intake,'save',interrupt)
    try:
        wb.execute_run(job['runId'])
    except OSError:
        pass
    assert calls==['segment-01','segment-02']
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET status='failed',reason='运行未完成' WHERE id=?",(job['runId'],))
    monkeypatch.setattr(intake,'save',save)
    rid=wb.retry_run(job['runId'])['runId']
    assert rid==job['runId']
    env.drain(rid)
    assert calls==['segment-01','segment-02']
    assert len(env.art(case["eid"],"prompts")["versions"])==1


def test_direct_shot_one_version(tmp_path):
    from test_segmentwriting import segment_text
    env,case,_,_=finishing_fixture(tmp_path,through_plan=True)
    wb,eid=env.wb,case['eid']
    writer={'create':{'provider':'codex'}}
    first=wb.create_task(eid,'prompts','写两段',prompt_images=False,executor=writer)
    env.codex.script=[lambda req:ExecOutcome(True,text=segment_text(req,"The dog pauses."))]*2
    env.drain(first['runId'])
    base=env.art(eid,'prompts')['versions'][-1]
    shot=case['plan']['shots'][0]['id']
    job=wb.create_task(eid,'prompts','只改 '+shot,base_version_id=base['id'],prompt_segments=['G01'],
                       prompt_images=False,executor=writer)
    env.codex.script=[lambda req:ExecOutcome(True,text=json.dumps(dict(edits=[dict(shotId=shot,before='The dog pauses.',after='The dog sits.')])))]
    calls=len(env.codex.calls)
    env.drain(job['runId'])
    assert len(env.codex.calls)==calls+1
    old,new=env.art(eid,'prompts')['versions']
    expected=old['content']['segments']
    expected['G01']['txt']=expected['G01']['txt'].replace('[Shot 1] The dog pauses.', '[Shot 1] The dog sits.')
    assert new['content']['segments']==expected


def test_direct_business(tmp_path):
    env,case,cid,_=finishing_fixture(tmp_path)
    wb=env.wb
    wb.save_episode_expert(case['eid'],'codex')
    env.codex.script=[lambda req:ExecOutcome(True,text='{"value":1}')]
    before=len(env.codex.calls)
    def judge():
        return wb._continuous_bounded_json(cid,'test','one','reply 内填写 {"value":1}',{},
            lambda answer: [] if answer=={'value':1} else ['invalid'])
    assert judge()==judge()
    assert len(env.codex.calls)==before+1
    assert env.codex.calls[-1].reply_format=='fields-v2'


def test_markdown_publish_partial(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={"G01":[8000]},through_plan=True)
    eid=case["eid"]
    vid,_=env.save_adopt(eid,"prompts",env.prompts_for(case["plan"],case["img"]["versionId"]))
    env.review_segments(vid,["G01"])
    wb.set_publish_settings(case['pid'],dict(copy_format="instrumental_v1", hook_emoji="🐱"))
    writer=env.role_executor(eid,"create",stage="publish")
    md="""## YouTube
### Title
Stay
### Description
A cat waits.
### Tags
cat, night
## Facebook
Title: Night
Description: A cat waits.
Topics: Cat Night Home
## Instagram
Description: A cat waits.
Topics: Cat Night Home
## TikTok
Title: Night
Description: A cat waits.
Hashtags: #Cat #Night #Home
## Music
music: enabled
tempoBpm: 90
suno_style: Strings
suno_exclude: vocals
cues: [{"segment":"G01","at":"00:00.000–00:08.000","action":"轻声进入"}]"""
    fix={"platforms":{"tiktok":{"tags":"cat, night"},"youtube":{"title":"Do not replace"}}}
    writer.script=[lambda r:ExecOutcome(True,text=md),lambda r:ExecOutcome(True,text=json.dumps(fix))]
    before=len(writer.calls)
    rid=wb.create_task(eid,"publish","写发布稿")['runId']
    env.drain(rid)
    assert len(writer.calls)==before+2
    assert "platforms.tiktok.tags" in writer.calls[-1].prompt
    version,=env.art(eid,'publish')['versions']
    assert version['content']['platforms']['youtube']['title']=='Stay'
    assert version['content']['platforms']['tiktok']['tags']=='cat, night'


def test_no_inferred_actions_or_copy():
    from workbench.intake import business_value
    from workbench.publishintake import read,partition
    from workbench.publishing import unified_draft_schema
    assert business_value('核对如下。\n```json\n{"action":"keep"}\n```\n依据见上。')=={'action':'keep'}
    for raw in ['理由是无需返修', '{"action":"adopt"} {"action":"revise"}',
                '{"action":"revise","action":"adopt"}','{"action":"adopt"']:
        assert business_value(raw) is None
    generic='### 标题\nStay\n### 简介\nThe cat waits.'
    assert read(generic)=={'platforms':{}}
    conflict=read('## YouTube\nTitle: Stay\nTitle: Go\nDescription: The cat waits.\nTags: cat')
    kept,_,missing=partition(conflict,unified_draft_schema({}),{})
    assert 'platforms.youtube.title' in missing
    assert kept==dict(platforms=dict(youtube=dict(description='The cat waits.',tags='cat')))
    assert read('### YouTube\n**标题**\n```text\nTitle: NOT A HEADER\n```')['platforms']['youtube']['title']=='Title: NOT A HEADER'


def test_chat_concurrent_retrieval_and_single_charge(api, official, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from workbench.usageaccounting import summarize_receipts, load_directory_receipts
    from workbench.db import connect
    wb,_=api
    project=wb.create_project('_template','离线并发恢复')['projectId']
    sent=[]
    def handle(r):
        sent.append(r.method)
        if r.method=='POST':
            return httpx.Response(200,json=dict(id='resp_test',status='queued'))
        assert r.url.path=='/v1/responses/resp_test'
        if len(sent)==2:
            return httpx.Response(404)
        return httpx.Response(200,json=response(text=BODY))
    mock_transport(monkeypatch,handle)
    job=wb.send_free_chat(project,"请展示示例",official.name,model="gpt-6.2-sol",effort="high")
    tid,aid=job['turnId'],job['attemptId']
    wb.execute_free_chat(tid,aid)
    assert sent==['POST','GET']
    assert wb.retry_free_chat(project,tid,aid)['attemptId']==aid
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _:wb.execute_free_chat(tid,aid),range(2)))
    with connect(wb.db_path) as db:
        assert tuple(db.execute("SELECT status,reply FROM free_turn WHERE id=?",(tid,)).fetchone())==('succeeded',BODY)
        assert db.execute("SELECT count(*) FROM storage_chat WHERE turn_id=?",(tid,)).fetchone()[0]==1
    assert sent==['POST','GET','GET']
    totals=summarize_receipts(load_directory_receipts(wb.store.run_dir(aid)))['knownTotals']
    assert totals['requests']==1 and totals['totalTokens']==140


def test_cold_saved_before_diagnostic_restart(tmp_path):
    env=Env(tmp_path)
    _,eid=env.new_episode(plan={"create":{"provider":"codex"},"review":{"provider":"antigravity"}})
    wb=env.wb
    env.adopt_story(eid)
    env.script(eid)
    skipped=wb.episode_view(eid)["skippedStages"].get("stress")
    if skipped:
        wb.set_optional_stage(eid,"stress",False,expected_reason=skipped)
    env.ag.cold_read_script=[lambda req:ExecOutcome(True,text=BODY)]
    env.ag.script=[lambda req:ExecOutcome(False,error_class='timeout')]
    rid=wb.create_task(eid,"stress","审查本集剧本")['runId']
    wb.execute_run(rid)
    assert (wb.store.run_dir(rid)/'cold_read/raw-response-1.txt').read_text()==BODY
    env.drain(wb.retry_run(rid)['runId'])
    assert len([r for r in env.ag.calls if r.purpose=='stress_cold_read'])==1
    assert env.art(eid,'stress')['versions'][-1]['content']['retelling']==BODY


def test_recover_historical_observation_before_retry(tmp_path):
    env,eid,vid=image_fixture(tmp_path)
    wb=env.wb
    with transaction(wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='bell'",(vid,eid))
    rid=wb.prepare_image_assess(eid,[vid],"old-obs",need_key="bell",context=dict(observationOnly=True))["runId"]
    raw='{"kind":"discussion","changes":[],"reply":"铜铃\n不证明声音。","observation":"黄铜"}'
    (wb.store.run_dir(rid)/'raw-response-1.txt').write_text(raw)
    with transaction(wb.db_path) as db:
        db.execute("UPDATE run SET status='failed',reason='回包两次不符合契约',format_attempts=1 WHERE id=?",(rid,))
    before=len(env.codex.calls)
    assert wb.retry_run(rid)['runId']==rid
    env.drain(rid)
    result=wb.finish_image_assess(rid)
    assert result[0]['observation']=='铜铃\n不证明声音。\n\n黄铜'
    assert wb.finish_image_assess(rid)==result
    assert len(env.codex.calls)==before


def test_generic_publish_never_syndicated_on_wakes(tmp_path):
    from test_continuous_wake import run_record
    from test_continuous_format_switch import claim
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(segments={'G01':[8000]},through_plan=True)
    eid=case['eid']
    vid,_=env.save_adopt(eid,'prompts',env.prompts_for(case['plan'],case['img']['versionId']))
    env.review_segments(vid,['G01'])
    cid=run_record(env,eid,stage='publish')
    writer=env.role_executor(eid,'create',stage='publish')
    writer.script=[lambda req:ExecOutcome(True,text='### 标题\nOnly One Title\n### 简介\nOne body.'),
                   *[lambda req:ExecOutcome(True,text='### YouTube\nTitle: Still incomplete')]*3]
    before=len(writer.calls)
    rid=wb.create_task(eid,'publish','发布文案')['runId']
    wb._continuous_cursor(cid,queue=[rid],ownedRuns=[rid],runId=rid)
    for cycle in range(4):
        if cycle:
            claim(wb,cid,auto=[] if cycle!=2 else None)
        with pytest.raises(Halt):
            wb._continuous_execute(cid)
        # One verified YouTube field, one bounded remaining-fields correction.
        # Wakes add nothing. Only cycle 2 is a new explicit director action.
        assert len(writer.calls)==before+(3 if cycle<2 else 4)
        assert not env.art(eid,'publish')['versions']


def test_locked_audio_and_finecut_handoff():
    from workbench.segmentintake import preserve_audio
    from workbench.finecut import snapshot
    text='subject_definitions:\nA cat.\noverall_soundscape:\nWind.\nThe cup taps wood.\nnon_diegetic_music:\nN/A'
    sound=dict(silent=False,bgm=False,ambience=['Wind.\nThe cup taps wood.'],dialogue=[])
    original=dict(txt=text,sound=sound,generation_settings={'audio':True})
    revision=dict(txt=text.replace('A cat.','A dog.').replace('Wind.','Thunder.').replace('N/A','Piano.'))
    preserve_audio(revision,original)
    assert revision==dict(original,txt=text.replace('A cat.','A dog.'))
    data=snapshot(dict(story={},script={},plan=dict(shots=[]),ep=dict(display_code='E01'),
                       adopted={},directions={},requiredImages=[],placements=[],segs=[dict(id='A')],
                       prompts=dict(segments=dict(A=revision))),'delivery',dict(englishTitle='Story',music='backup',cues=[]))
    assert data['sounds']==[dict(segment='A',sound=sound)]


def test_interrupted_scene_review_retrieves_only_the_pending_scene(tmp_path, monkeypatch):
    from test_plan_scene_review import _make_two_scene_episode, fake_review
    env, _, _, version, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    rid = wb.submit_review(version, 'interrupted-review')['runId']
    started, retrieved = [], []

    def review(req):
        started.append(req.workdir.parent.name)
        if len(started) == 1:
            return fake_review(req)
        receipt = dict(api='responses', state='submitted', responseId='scene-2', provider='codex',
                       binding='offline', runId=rid, purpose=req.purpose, attempt=1)
        (req.workdir / 'api-dispatch-1.json').write_text(json.dumps(receipt))
        return ExecOutcome(False, error_class='submission_unknown', diagnostic='已受理')

    def retrieve(req, receipt, key):
        retrieved.append((receipt['responseId'],req.workdir.parent.name))
        return ExecOutcome(True, structured=fake_review(req))

    env.codex.script=[review,review]
    env.drain(rid)
    assert started == ['review-scene-01','review-scene-02']
    monkeypatch.setattr(env.codex,'config',lambda:dict(binding='offline',auth='none'),raising=False)
    monkeypatch.setattr(responses_api,'retrieve_background',retrieve)
    before=len(env.codex.calls)
    assert wb.retry_run(rid)['runId']==rid
    env.drain(rid)
    assert len(env.codex.calls)==before and retrieved==[('scene-2','review-scene-02')]
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(rid,)).fetchone()[0]=='succeeded'


def test_playback_scope_and_explicit_sound_items():
    from workbench.segmentintake import named_shots, details
    shots=[dict(id='A',order=2),dict(id='B',order=1)]
    source='subject_definitions: A cat.\ndetailed_description:\n[Shot 1] Sit.\n[Shot 2] Wait.\noverall_soundscape: Wind.'
    assert named_shots(shots,'请改 [Shot 1] 的动作',single_segment=True,source=source)==['B']
    assert named_shots(shots,'只改第 1 个镜头',single_segment=True,source=source)==['A']
    assert named_shots(shots,'整段调整，参考 [{"id":"A"}]',single_segment=True,source=source)==[]
    with pytest.raises(ValueError):
        named_shots(shots,'只改 [Shot 3]',single_segment=True,source=source)
    assert details('- Wind.\n- Cup taps.')==dict(ambience=['Wind.','Cup taps.'])
    assert details('音效：\nWind.\nCup taps.')==dict(ambience=['Wind.','Cup taps.'])


def test_delivery_recovers_one_accepted_decision(tmp_path,monkeypatch):
    from workbench.deliveryrepair import assess
    from workbench.videoreview import MediaSubmissionUnknown
    env,case,cid,_=finishing_fixture(tmp_path)
    wb=env.wb
    material=dict(segments=['G01'],current={'G01':'A cup falls.'})
    answer=dict(action='keep',segment='',quote='A cup falls.',reason='与采用稿一致')
    seen=[]
    def start(req):
        seen.append('start')
        receipt=dict(runId=req.run_id,purpose=req.purpose,api='responses',provider='codex',
                     responseId='resp_delivery',binding='offline',state='submitted')
        (req.workdir/'api-dispatch-1.json').write_text(json.dumps(receipt))
        return ExecOutcome(False,error_class='submission_unknown')
    def retrieve(req,receipt,key):
        seen.append(receipt['responseId'])
        return ExecOutcome(True,structured=answer)
    monkeypatch.setattr(env.codex,'config',lambda:dict(binding='offline',auth='none'),raising=False)
    monkeypatch.setattr(responses_api,'retrieve_background',retrieve)
    env.codex.script=[start,start]
    with pytest.raises(MediaSubmissionUnknown):
        assess(wb,cid,case['eid'],material)
    assert assess(wb,cid,case['eid'],material)==answer
    assert assess(wb,cid,case['eid'],material)==answer
    assert seen==['start','resp_delivery']
