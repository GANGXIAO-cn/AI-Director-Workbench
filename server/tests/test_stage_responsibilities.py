"""R2: accepted materials are inputs, not prompt-stage approval requests."""
from test_continuous_finishing import finishing_fixture
from workbench.continuous_images import usable
from workbench.materialcontext import binding_context


def test_prompt_finish_never_reassesses_or_writes_observations(tmp_path,monkeypatch):
    env,case,cid,vid=finishing_fixture(tmp_path,True);wb=env.wb
    def forbidden(*a,**kw):raise AssertionError('prompt assembly must not reassess materials')
    monkeypatch.setattr(wb,'assess_images',forbidden)
    monkeypatch.setattr(wb,'_continuous_reference_props',forbidden)
    monkeypatch.setattr(wb,'save_shot_observation',forbidden)
    assert wb._continuous_shot_observations(cid,vid)==vid
    assert not any('逐镜' in e or '观察' in e for e in wb.adoption_gate(vid)['formatErrors'])
    job=wb.start_prompt_review(vid,'G01','cold_read','r2-review')
    assert job['runId']


def test_material_missing_still_fails_assembly(tmp_path):
    env,case,cid,vid=finishing_fixture(tmp_path,True);wb=env.wb
    content=wb._continuous_version(vid)
    content['segments']['G01']['refs'][0]['assetVersionId']='missing-image'
    with env.db() as db:errors=wb._prompt_reference_errors(db,case['eid'],content['segments'])
    assert any('不在本集' in e for e in errors)


def test_visible_roles_determine_cast_without_another_image_call(tmp_path,monkeypatch):
    env,case,cid,vid=finishing_fixture(tmp_path,True);wb=env.wb
    with env.db() as db:db.execute("UPDATE cast_cell SET status='unclear' WHERE episode_id=?",(case['eid'],))
    monkeypatch.setattr(wb,'assess_images',lambda *a,**k:(_ for _ in ()).throw(AssertionError('unexpected assessment')))
    wb._continuous_cast(cid)
    assert all(row['cells']['阿福']['status']=='ok' for row in wb.cast_matrix(case['eid'])['rows'])


def test_limited_minor_and_legacy_binding():
    assert usable(dict(verdict='limited',critical=[],minor=[dict(text='背景差异')]))
    assert not usable(dict(verdict='blocked',critical=[dict(type='anatomy')]))
    value=binding_context(dict(assetVersionId='v',role='镜头参考',shots=['s']))
    assert value['usage']=='legacy' and value['observation'] is None


def test_old_judgment_resume_keeps_evidence_and_candidate(tmp_path):
    env,case,cid,vid=finishing_fixture(tmp_path,True);wb=env.wb
    receipts={'引用用途核对:G01:v':dict(result={'mode':'unresolved'})}
    wb._continuous_cursor(cid,phase='judgment',judgmentKind='引用用途核对',promptCandidate=vid,judgmentReceipts=receipts)
    wb._continuous_update(cid,state='paused',reason='旧门槛')
    with env.db() as db:wb._claim_resume(db,cid)
    cursor=wb._continuous_record(cid)['cursor']
    assert cursor['promptCandidate']==vid and cursor['judgmentReceipts']==receipts
    assert cursor['retiredGates']['prompt-material-v1']['status']=='no_longer_required'
    wb._continuous_update(cid,state='paused')
    with env.db() as db:
        wb._claim_resume(db,cid)
        logs=db.execute("SELECT detail FROM ai_decision WHERE continuous_id=? AND kind='decide_skip'",(cid,)).fetchall()
    assert len(logs)==1



def test_without_observation_adopt_review_export_and_verify(tmp_path):
    from pathlib import Path
    import json
    env,case,cid,vid=finishing_fixture(tmp_path,True);wb=env.wb
    eid=case['eid'];content=wb._continuous_version(vid)
    assert all(not r.get('visualReviewId') for e in content['segments'].values() for r in e['refs'])
    wb.adopt(env.art(eid,'prompts')['id'],vid,env.art(eid,'prompts')['adopted_version_id'],'r2-adopt')
    env.review_segments(vid,list(content['segments']))
    result=wb.deliver(eid,'trial','r2-delivery',['G01'])
    assert wb.verify_delivery(result['deliveryId'])['ok']
    page=(Path(result['path'])/'逐镜参考.html').read_text()
    assert '未登记历史观察' in page
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM shot_image_observation WHERE episode_id=?',(eid,)).fetchone()[0]==0
    assert all(wb.prompt_review_status(vid)[sid]['ok'] for sid in content['segments'])
    content['segments']['G01']['materialUses']=[{'usage':'legacy'}]
    new=wb.save_manual(env.art(eid,'prompts')['id'],vid,content,'metadata-only')['versionId']
    assert all(wb.prompt_review_status(new)[sid]['ok'] for sid in content['segments'])


def test_binding_structure_rejects_wrong_scope_without_image_review(tmp_path):
    from workbench import shotrefs
    import pytest
    env,case,cid,vid=finishing_fixture(tmp_path,True);wb=env.wb;eid=case['eid']
    with env.db() as db:
        packet=shotrefs.segment_packet(wb,db,eid,wb._adopted_plan(db,eid),wb._cast_matrix(db,eid),'G01',wb._continuous_version(vid)['segments']['G01'])
    assert shotrefs.check_binding_structure(packet['files'].__getitem__,packet['manifest'])['status']=='passed'
    packet['manifest']['segments'][0]['references'][0]['shots']=['unknown-shot']
    with pytest.raises(ValueError,match='作用镜头'):
        shotrefs.check_binding_structure(packet['files'].__getitem__,packet['manifest'])


def test_role_summary_mismatch_full_delivery_without_retired_receipt(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from workbench import shotrefs
    env, case, cid, vid = finishing_fixture(tmp_path, True, spec_overrides=dict(targetDuration='story_driven'))
    wb, eid = env.wb, case['eid']
    packet_for = shotrefs.segment_packet

    def stale_summary(*args, **kwargs):
        packet = packet_for(*args, **kwargs)
        packet['manifest']['segments'][0]['on_screen_roles'] = []
        return packet

    monkeypatch.setattr(shotrefs, 'segment_packet', stale_summary)
    before=len(env.codex.calls),len(env.ag.calls),env.images.sent
    with env.db() as db:
        tasks=db.execute('SELECT count(*) FROM task').fetchone()[0]
    assert not wb.adoption_gate(vid)['formatErrors']
    wb._continuous_adopt(cid, 'prompts', vid)
    assert env.art(eid, 'prompts')['adopted_version_id'] == vid
    assert wb.delivery_problems(eid, 'full')[0] == []
    delivery = wb.deliver(eid, 'full', 'role-summary-delivery')
    verification = wb.verify_delivery(delivery['deliveryId'])
    assert verification['ok'], verification
    assert wb.verify_delivery(delivery['deliveryId'])['ok']
    assert (len(env.codex.calls),len(env.ag.calls),env.images.sent)==before
    with env.db() as db:
        assert db.execute('SELECT count(*) FROM task').fetchone()[0]==tasks
    root = Path(delivery['path'])
    episode = json.loads((root / 'episode.json').read_bytes())
    assert episode['scope'] == 'full'
    assert 'prompt_review' not in episode
    assert episode['workbench']['shotBindingPolicy'] == 'actual-inputs-v1'
    index = episode['workbench']['shotReferencePackets']
    assert set(index) == {'G01', 'G02'}
    for path in index.values():
        assert json.loads((root / path).read_bytes())['segments'][0]['on_screen_roles'] == []


def test_legacy_receipt_with_shot_references_requires_role_summary(tmp_path):
    import json
    import pytest
    from workbench import promptreceipt, shotrefs
    from workbench.storage import canonical, sha256_bytes

    env, case, _, vid = finishing_fixture(tmp_path / 'workbench', True)
    wb, eid = env.wb, case['eid']
    sid = 'G01'
    entry = wb._continuous_version(vid)['segments'][sid]
    with env.db() as db:
        packet = shotrefs.segment_packet(wb, db, eid, wb._adopted_plan(db, eid),
                                         wb._cast_matrix(db, eid), sid, entry)
    root = tmp_path / 'legacy-package'
    files = {}
    def put(name, data):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        files[name] = sha256_bytes(data)

    source = packet['manifest']
    assets = [dict(asset, path=f"assets/{asset['id']}.png") for asset in source['assets']]
    for asset in assets:
        put(asset['path'], wb.asset_bytes(asset['id']))
    segment = dict(id=sid, prompt='G01.txt', references=[dict(r) for r in source['segments'][0]['references']])
    put(segment['prompt'], entry['txt'].encode())
    paths = dict(requirements='requirements.json', story='story.json', plan='plan.json')
    episode = dict(schema_version=2, assets=assets, segments=[segment], prompt_review=paths,
                   workbench=dict(page=dict(version=2, bindings=[])))
    put(paths['requirements'], canonical(dict(role='提示词和逐镜引用审核')))
    put(paths['story'], canonical(dict(scene='阿福巡店')))
    def write_reviewed_plan():
        plan = dict(segment=dict(id=sid), shotReferences=packet)
        put(paths['plan'], canonical([dict(role='plan_segment', text=json.dumps(plan, ensure_ascii=False))]))

    write_reviewed_plan()
    shotrefs.export_packets(root, episode, put)
    put('episode.json', canonical(episode))
    expected = promptreceipt.inputs(episode, lambda name: (root / name).read_bytes(), wb.asset_bytes)[sid]
    put('review.md', ('覆盖段：G01\n冷读观察：阿福巡店\n对照结论：本段提示词与引用图对应\n结论：通过\n问题处理：无\n'
                      + 'TXT哈希：' + expected['txt_sha256'] + '\n输入图片：' + json.dumps(expected['images'])).encode())
    assert 'shotBindingPolicy' not in episode['workbench']
    assert promptreceipt.verify_package(root, episode, files)['status'] == 'passed'

    # The exported packet and the frozen review must agree, so change the same
    # summary in both. The shot table, image bytes and review hashes stay intact.
    assert source['segments'][0]['on_screen_roles'] == ['阿福']
    source['segments'][0]['on_screen_roles'] = []
    write_reviewed_plan()
    put(episode['workbench']['shotReferencePackets'][sid], canonical(source))
    with pytest.raises(ValueError, match='^G01：逐镜角色与本段出镜登记不一致$'):
        promptreceipt.verify_package(root, episode, files)
