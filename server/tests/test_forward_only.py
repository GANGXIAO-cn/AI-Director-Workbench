"""Offline incident replays with synthetic production data."""
import json
import pytest
from helpers import Env
from test_stress_repairs import discussion
from test_continuous_wake import run_record
from workbench import localrevision
from workbench.executors.fake import draft, sections


def calls(env):
    return [req for ex in env.wb.executors.values() for req in getattr(ex, 'calls', ())]


def board_replay_fixture():
    # Preserve the shot timing and target boundaries needed to reproduce the incident.
    durations = {
        'SC01-S01': (2, 1, 2, 1, 2, 2),
        'SC02-S01': (2, 2, 1, 1, 2),
        'SC03-S01': (1, 2, 2, 2, 2, 2),
        'SC04-S01': (2, 2, 2, 3),
        'SC05-S01': (2, 2, 1, 1, 2),
        'SC06-S01': (2, 2, 3, 1, 2),
        'SC06-S02': (1, 2, 3, 2, 2, 2),
        'SC07-S01': (1, 1, 1, 1, 1, 2, 1),
        'SC08-S01': (2, 1, 2, 2, 1, 2),
        'SC09-S01': (2, 1, 1, 2),
    }
    segments = [dict(id=key, order=i, strategy='flex') for i, key in enumerate(durations, 1)]
    shots = []
    for segment, times in durations.items():
        scene = segment.split('-')[0]
        for position, seconds in enumerate(times, 1):
            shot = f'{segment}_S{position:02d}'
            shots.append(dict(id=shot, segment=segment, order=len(shots)+1, duration_ms=seconds*1000,
                              camera='中景', action=f'{shot} 工作人员查看货架标签。',
                              origin=dict(scene=scene, line='工作人员清点货架。'),
                              propStates={}, visibleRoles=[]))
    reply = dict(stage='script', mode='upstream', reason='两个场次的动作衔接需要调顺。', whereIds=[
        'SC06-S02', 'SC06-S02_S02', 'SC06-S02_S04', 'SC06-S02_S05', 'SC06-S02_S06', 'SC07-S01_S02', 'SC07-S01_S04',
    ])
    return dict(segments=segments, shots=shots, reply=reply)


@pytest.mark.parametrize("document_mode",[False,True])
def test_e35_current_board_only(tmp_path,document_mode):
    data = board_replay_fixture()
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode(code='E35')
    env.image(pid,eid)
    env.adopt_story(eid)
    env.script(eid)
    plan = dict(segments=data['segments'], shots=data['shots'])
    for edition in (1,2):
        env.save_adopt(eid,'plan',dict(plan,notes=f'事故前候选 R0{edition}'),'board-'+str(edition))
    original, _ = env.save_adopt(eid, 'plan', dict(plan, notes='事故前 R03'), 'first-board')
    assert env.art(eid,'plan')['versions'][-1]['display_no']==3
    reviewed = wb.submit_review(original, 'first-review')['runId']
    env.drain(reviewed)
    gate = wb.adoption_gate(original)
    assert gate['review']
    env.save_adopt(eid,'stress',dict(retelling='归垫',scope='本集',diagnosis='跟踪动作',issues=[],options=[],
                                    productionNotes=[dict(id='P02',note='看清归垫与追球如何衔接',sceneIds=['SC06','SC07'])]),'P02')
    cid = run_record(env, eid, stage='plan')
    env.codex.strict_schema = not document_mode
    ids = data['reply']['whereIds']
    repairs = dict(zip([x for x in ids if x != 'SC06-S02'], [
        '狗的后足离开地垫，女主人才卷起地垫；LEO抱鸭离开。',
        '交叉剪辑：球仍在草地滚动。女主人抱垫沿露台穿过木侧门。',
        '沿门外通路接到邻居门前，女主人将垫的一边着地，展开另一边。',
        '垫角压平再松手。切回同一时段的小狗追上滚动的球。',
        '承接追球动作，小狗叼起球立刻折返，经过木侧门时抬头。',
        '切小狗视角：压平的地垫已经在门槛前，女主人让开通路。']))
    def expert_reply(req,answer):
        if document_mode:
            return dict(kind='discussion',reply=json.dumps(answer,ensure_ascii=False),directorRequest='',fields={})
        return discussion(req,answer)
    before=len(calls(env))
    def respond(req):
        manifest=wb.run_manifest(req.run_id)['manifest']
        assert manifest['stage']=='plan'
        if manifest.get('judgmentKind')=='分镜分场核对':
            packet=json.loads(sections(req.prompt)['judgment_materials'])
            assert packet.get('reviewScene')
            return expert_reply(req,dict(finding='本场核实了归垫和追球的时间交接。'))
        if manifest.get('judgmentKind')=='本阶段动作处理':
            return expert_reply(req,dict(stage='plan',instruction='交叉剪归垫与追球两条动作线，压平垫角再接小狗衔球返程的视线。'))
        if manifest.get('judgmentKind'):
            packet=json.loads(sections(req.prompt)['judgment_materials'])
            locs=set(packet.get('locations',{}))
            sc_ids=[w for w in data['reply']['whereIds'] if w in locs]
            return expert_reply(req,dict(data['reply'],whereIds=sc_ids or data['reply']['whereIds']))
        packet=json.loads(sections(req.prompt)['local_material'])
        assert len({s['segment'] for s in packet['shots']})==1
        targets={s['id'] for s in packet['shots']}
        assert targets <= repairs.keys()
        rows=[dict(id=k,action=v) for k,v in repairs.items() if k in targets]
        neighbour = next(k for k in repairs if k not in targets)
        rows.append(dict(id=neighbour, action='模型误改了另一段，此行不得进入合稿'))
        if document_mode:
            assert req.schema is None
            return dict(shots=rows, notes='越界备注', productionNoteResponses='不是登记格式')
        return draft(req, shots=json.dumps(rows, ensure_ascii=False), notes='越界备注',
                     productionNoteResponses='不是登记格式')
    env.codex.script=[respond]*12
    vid=localrevision.route_note(wb,cid,'plan',original,'P02','归垫与衔球返程时序')
    new=wb._continuous_version(vid)
    assert (len(new['segments']),len(new['shots']))==(10,54)
    assert new['segments']==plan['segments']
    assert new['notes'] == '事故前 R03' and 'productionNoteResponses' not in new
    for old, updated in zip(plan['shots'],new['shots']):
        assert updated==(dict(old,action=repairs[old['id']]) if old['id'] in repairs else old)
    assert wb.adoption_gate(original)['review']==gate['review']
    actual=calls(env)[before:]
    assert sum('===== local_material' in r.prompt for r in actual)==2
    assert localrevision.route_note(wb,cid,'plan',original,'P02','归垫与衔球返程时序')==vid
    assert len(calls(env))==before+len(actual)
    from workbench import revisionreview
    acceptance=revisionreview.prepare(wb,cid,'plan',vid)
    assert acceptance and set(acceptance[1]['checked'])=={'SC06-S02','SC07-S01'}
    assert acceptance[1]['firstReviewId']==gate['review']['id']
    def accept(req):
        kind=wb.run_manifest(req.run_id)['manifest']['judgmentKind']
        if kind=='分镜分场核对':
            packet=json.loads(sections(req.prompt)['judgment_materials'])
            assert packet.get('reviewScene')
            return expert_reply(req,dict(finding='本场接点成立'))
        assert kind=='返修验收'
        return expert_reply(req,dict(action='adopt',reason='六处动作按并行时间交叉呈现，压平后接叼球返回的视线，两个接点成立。'))
    env.codex.script=[accept]*3
    wb._continuous_adopt(cid,'plan',vid)
    assert env.art(eid,'plan')['adopted_version_id']==vid
    assert all(wb.run_manifest(r.run_id)['manifest']['stage']=='plan' for r in calls(env)[before:] if r.purpose!='expert_rule')
    assert wb.adoption_gate(vid)['revisionAcceptance']['firstReviewId']==gate['review']['id']



def test_e28_two_original_issues_only(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    _,eid=env.new_episode(code='E28')
    env.adopt_story(eid)
    scenes=[dict(id=str(i),heading='场'+str(i),action=action) for i,action in enumerate(
        ['堆起鞋盒','MILO 顺着向下的盒盖上高处','盒塔摇晃','LEO 托住盒子','最后一个盒子就位','MILO 四足蹬地起跑'],1)]
    base,_=env.save_adopt(eid,'script',dict(scenes=scenes),'script')
    issues=[dict(id=k,stage=s,severity='blocking',sceneIds=[i],problem=p,evidence=e) for k,s,i,p,e in [
        ('I1','01','6','后腿起跑','四足蹬地'),('I2','05','2','盒盖斜桥方向矛盾','向下的盒盖')]]
    options=[dict(issueId=i['id'],proposal=i['problem'],repairScope=i['sceneIds'][0]) for i in issues]
    wb.open_stage(eid,'stress')
    report,_=env.save_adopt(eid,'stress',dict(scope='剧本',retelling='搭桥',diagnosis='动作矛盾',issues=issues,options=options),'report')
    before=len(calls(env))
    chosen={'2':'盒盖一端搭长盒顶，一端搭高盒边，MILO 沿斜桥向上走。','6':'MILO 前爪收拢，用两条后腿蹬地起跑。'}
    def respond(req):
        m=wb.run_manifest(req.run_id)['manifest']
        assert m['repairSceneIds']==['2','6'] and '盒塔摇晃' not in req.prompt
        if m['stage']=='script':
            changes = [dict(s, action=chosen[s['id']]) for s in scenes if s['id'] in chosen]
            changes.append(dict(scenes[2], action='越界改第三场'))
            return draft(req, scenes=json.dumps(changes, ensure_ascii=False), notes='越界备注',
                         decisionNotes='不是登记格式', productionNoteResponses='无关字段')
        assert m['repairStep']['action']=='verify' and all(text in req.prompt for text in chosen.values())
        return discussion(req,[dict(id=i['id'],status='已解决',note=chosen[i['sceneIds'][0]]) for i in issues])
    env.codex.script=[respond]*2
    start=wb.start_repair_plan(eid,'report','repair',report,{'I1':0,'I2':0})
    cid=run_record(env,eid,stage='stress')
    assert wb._continuous_repair(cid,start['planId'])=='done'
    step=wb.stress_worklist(eid)['plans'][0]['steps'][0]
    assert step['state']=='done' and env.art(eid,'script')['adopted_version_id']==step['versionId']
    assert wb.stress_worklist(eid)['plans'][0]['state']=='done'
    assert [wb.run_manifest(r.run_id)['manifest']['stage'] for r in calls(env)[before:] if r.purpose!='expert_rule']==['script','stress']
    assert wb._continuous_version(step['versionId']) == dict(
        wb._continuous_version(base), scenes=[dict(s, action=chosen.get(s['id'], s['action'])) for s in scenes]
    )


def test_e30_nine_version_notices_and_real_missing_reference(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    case=env.full_episode(code='E30',segments={'G01':[8000],'G02':[9000]},deliver=False)
    eid=case['eid']
    cid=run_record(env,eid,stage='delivery')
    with env.db() as db:
        art=dict(db.execute("SELECT * FROM artifact WHERE episode_id=? AND stage='publish'",(eid,)).fetchone())
        for i in range(9):
            wb._record_impacts(db,art,[dict(target='workflow:prompts',reason='版本变更待复核')],'workflow_change','publish:history-'+str(i))
    image=env.image(case['pid'],eid,name='商品原图',rgb=(123,100,20))['versionId']
    wb.mark_image(eid,image,'required',requirement={'targetSegments':['G02']})
    before=len(calls(env))
    assert [p['kind'] for p in wb.delivery_checklist(eid)['problems']]==['required_reference']
    assert wb._continuous_prepare_handoff(cid)
    assert len(calls(env))==before
    delivered=wb.deliver(eid,'full','checked')
    assert wb.verify_delivery(delivered['deliveryId'])['ok']
    assert not wb.delivery_checklist(eid)['problems']
    assert not [r.purpose for r in calls(env)[before:] if r.purpose!='expert_rule']
    _, package = wb.delivery_problems(eid,'full')
    old_prompts=wb._continuous_version(case['prompts'])['segments']
    assert package['prompts']['segments']['G01']==old_prompts['G01']
    assert package['prompts']['segments']['G02']!=old_prompts['G02']
    assert env.art(eid,'prompts')['adopted_version_id']==case['prompts']


def test_e30_sixty_second_package_corrects_one_window(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    segments={f'G{n:02d}':[12000] for n in range(1,6)}
    case=env.full_episode(code='E30',segments=segments,deliver=False)
    eid=case['eid']
    cid=run_record(env,eid,stage='delivery')
    with env.db() as db:
        db.execute("UPDATE kickoff SET spec=json_set(spec,'$.targetDuration','over_60') WHERE episode_id=?",(eid,))
    base=wb._continuous_version(case['prompts'])['segments']
    before=len(calls(env))
    def extend_last_window(req):
        assert req.purpose=='delivery_repair'
        item=json.loads(req.prompt.splitlines()[-1])
        assert item['segment']=='G05' and item['minimumMs']==13000
        shot,=item['shots']
        return dict(txt=item['current']['txt'].replace('00:12.000','00:13.000'),
                    durations=[dict(shot=shot['id'],ms=13000)],reason='只延长收尾镜头的停留时间')
    wb.executors[wb.episode_expert(eid)['provider']].script=[extend_last_window]
    assert wb._continuous_prepare_handoff(cid)
    problems,ctx=wb.delivery_problems(eid,'full')
    assert not problems and ctx['lay']['total_ms']==61000
    for sid in list(segments)[:-1]:
        assert ctx['prompts']['segments'][sid]==base[sid]
    assert wb._continuous_version(case['prompts'])['segments']==base
    assert wb.verify_delivery(wb.deliver(eid,'full','sixty-one-seconds')['deliveryId'])['ok']
    assert [r.purpose for r in calls(env)[before:] if r.purpose!='expert_rule']==['delivery_repair']


def test_concurrent_story_fields_preserve_both_edits(tmp_path):
    env=Env(tmp_path)
    _,eid=env.new_episode()
    wb=env.wb
    base=env.adopt_story(eid)
    story=wb._continuous_version(base)
    def queue(field):
        return wb.create_task(eid,'story','只修改'+field,base_version_id=base,manuscript_scope={field:None})['runId']
    title,summary=queue('title'),queue('synopsis')
    env.codex.script=[lambda req:draft(req,title='新的交班日'),lambda req:draft(req,synopsis=story['synopsis']+'他交回钥匙。',title='越界的标题')]
    env.drain(title)
    env.drain(summary)
    with env.db() as db:
        first=db.execute('SELECT id FROM version WHERE source_run_id=?',(title,)).fetchone()[0]
        latest=db.execute('SELECT content,base_id FROM version WHERE source_run_id=?',(summary,)).fetchone()
    assert latest['base_id']==first
    assert json.loads(latest['content'])==dict(story,title='新的交班日',synopsis=story['synopsis']+'他交回钥匙。')


def test_single_music_cue_cannot_rewrite_other_windows():
    from workbench import manuscriptscope
    old={'cues':[{'at':'00:00','action':'响起前奏'},{'at':'00:04','action':'弦乐进入'}]}
    scope={'cues':['2']}
    assert manuscriptscope.selected('publish',old,scope)=={'cues':[dict(old['cues'][1],_row='2')]}
    revised=manuscriptscope.merge('publish',old,scope,{'cues':[dict(_row='1',action='越界'),dict(_row='2',at='00:05')]})
    assert revised['cues']==[old['cues'][0],dict(old['cues'][1],at='00:05')]



def test_recovered_first_draft_cannot_overwrite_adopted_story(tmp_path):
    import pytest
    from workbench.errors import Conflict
    env=Env(tmp_path)
    _,eid=env.new_episode()
    first=env.wb.create_task(eid,'story','第一稿')['runId']
    adopted=env.adopt_story(eid)
    before=len(calls(env))
    assert env.wb.execute_run(first)==[]
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(first,)).fetchone()[0]=='stopped'
    with pytest.raises(Conflict,match='首稿已完成'):
        env.wb.retry_run(first,command_id='retry-expired-first-draft')
    assert len(calls(env))==before
    assert env.art(eid,'story')['adopted_version_id']==adopted



def test_duplicate_first_draft_stops_before_dispatch_even_before_adoption(tmp_path):
    env=Env(tmp_path)
    _,eid=env.new_episode()
    wb=env.wb
    first,duplicate=[wb.create_task(eid,'story','起草本集故事')['runId'] for _ in range(2)]
    env.drain(first)
    before=len(calls(env))
    assert wb.execute_run(duplicate)==[]
    assert len(calls(env))==before
    art=env.art(eid,'story')
    assert not art['adopted_version_id'] and len(art['versions'])==1
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(duplicate,)).fetchone()[0]=='stopped'


def test_e35_resume_frozen_unscoped_job_fills_only_missing_segment(tmp_path,monkeypatch):
    from workbench.continuous import Halt
    from test_planwriting import make_shooting_episode
    data=board_replay_fixture()
    original=dict(segments=data['segments'],shots=data['shots'])
    missing='SC06-S03'
    specs=[]
    for seg in original['segments']:
        sid=seg['id']
        specs.append(dict(id=sid,sceneId=sid.split('-')[0],duration_ms=sum(
            s['duration_ms'] for s in original['shots'] if s['segment']==sid),action=seg.get('purpose') or '当前动作'))
        if sid=='SC06-S02':
            specs.append(dict(id=missing,sceneId='SC06',duration_ms=8000,action='归垫后接住抛球动作'))
    for i,spec in enumerate(specs,1):spec['order']=i
    env,_,eid=make_shooting_episode(tmp_path,specs)
    wb=env.wb
    shared=dict(id='P01',note='狗的起点保持一致',sceneIds=['SC01'])
    def report(notes,key):
        return env.save_adopt(eid,'stress',dict(retelling='归垫',scope='本集',diagnosis='检查时序',
            issues=[],options=[],productionNotes=notes),key)[0]
    old=report([shared,dict(id='P02',note='原时序',sceneIds=['SC06']),dict(id='P07',note='原提醒',sceneIds=['SC04'])],'old-report')
    report([shared,dict(id='P02',note='按新时序归垫',sceneIds=['SC06'])],'current-report')
    rows=[dict(id=key,owner='plan',status='applied',whereIds=['SC01-S01'],reportVersionId=old)
          for key in ('P01','P02','P07')]
    original['productionNoteResponses']=rows
    art=env.art(eid,'plan')
    vid=wb.save_manual(art['id'],None,original,'board')['versionId']
    job=wb.create_task(eid,'plan','按结构错误修正：分镜须沿用剧本拍摄段号及顺序',base_version_id=vid)
    rid=job['runId']
    with env.db() as db:
        old=db.execute('SELECT * FROM run WHERE id=?',(rid,)).fetchone()
        header,entries=wb._snapshot_parts(old)
        header.pop('locateManuscript',None)
        frozen=wb._enqueue_snapshot(db,header,entries,0)
        db.execute("UPDATE run SET status='failed',reason='运行未完成',diagnostic='已有分镜须先定位本次修改的拍摄段' WHERE id=?",(frozen,))
    cid=run_record(env,eid,stage='plan',progressStage='plan',phase='draft')
    wb._continuous_cursor(cid,ownedRuns=[frozen],queue=[frozen],runId=frozen)
    wb._continuous_update(cid,state='failed',reason='外部服务未能完成请求：已有分镜须先定位本次修改的拍摄段')
    writes=[]
    def writer(req):
        batch=json.loads(sections(req.prompt)['plan_batch'])
        writes.append(batch['segmentIds'])
        assert batch['segmentIds']==[missing]
        shots=[dict(segment=missing,duration_ms=d,camera='中景',action='接球',attention='球',
                    txtAnchor='接球',continuity='接前镜',visibleRoles=[],propStates={}) for d in (3000,3000,2000)]
        return draft(req,segments=json.dumps([dict(id=missing,strategy='flex',purpose='补足本段')]),shots=json.dumps(shots))
    env.codex.script=[writer,writer]
    # Follow the actual resume and scheduler up to adoption, without continuing to media production.
    seen=[]
    def stop_at_adoption(current,stage,version):
        assert current==cid and stage=='plan'
        seen.append(version)
        raise Halt()
    monkeypatch.setattr(wb,'_continuous_adopt',stop_at_adoption)
    wb.resume_continuous(cid,'director-resume')
    assert writes==[[missing]] and len(seen)==1
    doc=wb._continuous_version(seen[0])
    assert [s['id'] for s in doc['segments']]==[s['id'] for s in specs]
    def creative(rows):
        return [{k:v for k,v in s.items() if k!='order'} for s in rows]
    assert creative([s for s in doc['shots'] if s['segment']!=missing])==creative(original['shots'])
    assert creative([s for s in doc['segments'] if s['id']!=missing])==creative(original['segments'])
    assert wb._continuous_version(vid)['productionNoteResponses']==rows
    assert doc['productionNoteResponses']==[rows[0]]
    assert not any(req.run_id==frozen for req in calls(env))


def test_e36_asset_design_scope_strips_non_body_registration_keys():
    from workbench import manuscriptscope

    doc = dict(
        assets=[
            dict(id='poodle-pack-blowout', name='炸毛贵宾犬群'),
            dict(id='prop-vacuum-blower', name='吹风机'),
            dict(id='untouched-card', name='未点名卡'),
        ]
    )
    fields = manuscriptscope.catalog('asset_design', doc)
    mixed = dict(
        assets=['poodle-pack-blowout', 'prop-vacuum-blower'],
        productionNoteResponses=['P01', 'P02', 'P03'],
    )
    assert manuscriptscope.validate(mixed, fields) == []
    cleaned = manuscriptscope.strip_non_body_keys(mixed, fields)
    assert cleaned == dict(assets=['poodle-pack-blowout', 'prop-vacuum-blower'])
    chosen = manuscriptscope.selected('asset_design', doc, cleaned)
    assert [a['id'] for a in chosen['assets']] == ['poodle-pack-blowout', 'prop-vacuum-blower']
    # Purely invalid keys or registration-only keys without any writable body field still fail.
    assert manuscriptscope.validate(dict(productionNoteResponses=['P01']), fields)
    assert manuscriptscope.validate(dict(sceneIds=['poodle-pack-blowout']), fields)


def test_e36_cast_missing_identities_batched_into_single_problem(tmp_path):
    from workbench.continuous import UserChange

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    env.adopt_story(eid)
    env.save_adopt(
        eid,
        'characters',
        dict(characters=[
            dict(id='milo', name='MILO', identity='主角猫', goal='逃跑', behavior='动作敏捷'),
            dict(id='cafe-patrons', name='路人', identity='咖啡馆顾客', goal='喝咖啡', behavior='护杯'),
            dict(id='poodle-walkers', name='遛狗人', identity='街头遛狗者', goal='遛狗', behavior='拉绳'),
        ]),
        'chars',
    )
    env.save_adopt(
        eid,
        'script',
        dict(
            scenes=[dict(id='s01', heading='场1', action='路人在咖啡馆护杯'), dict(id='s02', heading='场2', action='遛狗人拉紧牵引绳')],
            shootingSegments=[
                dict(id='seg01', sceneId='s01', order=1, duration_ms=5000),
                dict(id='seg02', sceneId='s02', order=2, duration_ms=5000),
            ],
        ),
        'script',
    )
    plan = dict(
        segments=[
            dict(id='seg01', order=1, strategy='direct', purpose='段1'),
            dict(id='seg02', order=2, strategy='direct', purpose='段2'),
        ],
        shots=[
            dict(id='seg01_S01', segment='seg01', order=1, duration_ms=5000, action='路人出现', visibleRoles=['cafe-patrons'], propStates={}, origin=dict(scene='s01')),
            dict(id='seg02_S01', segment='seg02', order=2, duration_ms=5000, action='遛狗人出现', visibleRoles=['poodle-walkers'], propStates={}, origin=dict(scene='s02')),
        ],
    )
    env.save_adopt(eid, 'plan', plan, 'plan-1')
    cid = run_record(env, eid, stage='plan')
    with pytest.raises(UserChange):
        wb._continuous_cast(cid)
    nr = wb._continuous_record(cid)['cursor']['nextRepair']
    assert nr['segments'] == ['seg01', 'seg02']
    assert 'seg01 · cafe-patrons' in nr['reason'] and 'seg02 · poodle-walkers' in nr['reason']
