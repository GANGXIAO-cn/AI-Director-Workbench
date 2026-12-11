"""T34/T36. Both ways into 11 must hand the same adopted inputs to 12 and 13.

Use real local export/readers and simulated manuscript providers. No media worker,
account, external service, rendering or playback is needed to inspect a delivery.
"""
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from helpers import Env
from test_continuous_wake import run_record
from workbench import filmedit, videoapi, videoplan, videosegment
from workbench.videoqueue import VideoQueue


@pytest.mark.parametrize('mode', ['advanced', 'expert'], ids=['manual', 'expert'])
def test_delivery_and_repeated_downstream_reads_are_passive(tmp_path, mode):
    env = Env(tmp_path)
    wb = env.wb
    durations = {'G01': 8, 'G02': 7}
    case = env.full_episode(segments={s:[d * 1000] for s,d in durations.items()}, deliver=False)
    eid, img = case['eid'], case['img']['versionId']
    # Adopting the publication already produced v1. Add a real new requirement so
    # an old package with the same adopted text cannot masquerade as the current one.
    with env.db() as db:
        [prior] = db.execute('SELECT id FROM delivery WHERE episode_id=?', (eid,)).fetchall()
    older = wb.delivery_view(prior['id'])
    assert older['revision'] == 1 and not wb.delivery_checklist(eid)['evidence']['requiredImages']
    wb.mark_image(eid, img, 'required', ['S01','S02'], command_id='must-use',
                  requirement=dict(reason='保留角色身份图', targetSegments=list(durations)))
    if mode == 'expert':
        wb.set_cooperation_mode(eid, 'expert', 'advanced')
    episode = wb.episode_view(eid)
    assert episode['cooperationMode'] == mode
    adopted = {a['stage']: a['adopted_version_id'] for a in episode['artifacts'] if a['adopted_version_id']}
    assert adopted['prompts'] == case['prompts']
    script = wb._continuous_version(adopted['script'])

    def dispatches():
        return (len(env.codex.calls), len(env.ag.calls), len(env.claude.calls), env.images.sent)

    calls = dispatches()
    if mode == 'expert':
        cid = run_record(env, eid, stage='delivery', roleProtocol=True)
        assert wb._continuous_delivery(cid)
        finished = wb._continuous_record(cid)
        assert finished['state'] == 'done' and finished['choice'] is None
        did = finished['cursor']['deliveryId']
    else:
        did = wb.deliver(eid, 'full', 'director-delivery')['deliveryId']
    first = wb.delivery_view(did)
    assert did != older['id'] and first['revision'] == 2
    assert first['state'] == 'deliverable' and not first['packages']
    assert {s:v for s,v in first['versions'].items() if v} == adopted
    assert dispatches() == calls

    queue = VideoQueue(wb.store.root, wb.credentials)
    with queue.db() as db:
        assert not db.execute('SELECT 1 FROM job').fetchone()
        assert not db.execute('SELECT 1 FROM soundtrack').fetchone()
    app = FastAPI()
    app.include_router(videoapi.router(queue, False, wb))
    client = TestClient(app)
    route = '/api/video/' + did
    with env.db() as db, sqlite3.connect(queue.root / 'queue.sqlite') as media:
        # SQLite increments this on commits through *other* connections.
        revision = db.execute('PRAGMA data_version').fetchone()[0]
        for _ in range(2):
            checklist = wb.delivery_checklist(eid)
            assert not checklist['problems'] and checklist['includesPublish']
            evidence = checklist['evidence']
            assert evidence['segments'] == evidence['promptSegments'] == list(durations)
            assert evidence['durationMs'] == 15000 and evidence['shots'] == 2 and evidence['readableImages'] == 1
            assert evidence['requiredImages'] == [dict(name='阿福身份图', used=list(durations))]
            receipts = {r['stage']: r['version'] for r in checklist['roleReceipts']}
            for stage in ('script', 'plan', 'prompts', 'publish'):
                assert receipts[stage] == adopted[stage]
            assert wb.verify_delivery(did)['ok'] and wb.delivery_view(did) == first

            slots, read = videoplan.material(wb.store.root, did)
            packet = read('episode.json')
            assert packet['workbench']['deliveryId'] == did
            assert packet['workbench']['adopted'] == first['versions']
            [required] = packet['workbench']['requiredImages']
            assert required['versionId'] == img and required['usedHere'] == list(durations)
            assert client.get(route + '/references').json() == slots
            for sid, seconds in durations.items():
                segment, assets, _ = videosegment.load_segment(wb.store.root, did, sid)
                assert segment['id'] == sid and segment['params']['duration'] == seconds
                assert [s['asset'] for s in slots[sid]] == [img]
                assert segment['refs'][0]['assetId'] == img and assets[img]['sha256'] == required['sha256']
            assert filmedit.script_material(wb.store.root / first['relpath'])[0] == script
            for stage in ('package', 'finecut'):
                response = client.get(route, params={'conversation': stage})
                assert response.status_code == 200, response.text
                state = response.json()
                assert state['jobs'] == [] and not state['cut'] and not state['music']
                assert state['messages'] == []
            assert db.execute('PRAGMA data_version').fetchone()[0] == revision
            assert not media.execute('SELECT 1 FROM job').fetchone()
            assert not media.execute('SELECT 1 FROM soundtrack').fetchone()
            assert dispatches() == calls


def test_same_story_to_delivery_through_expert_and_manual_operations(tmp_path):
    """T34. Use the same offline drafts and card identities through both public flows."""
    import json
    env = Env(tmp_path)
    wb = env.wb
    plan = {role:dict(provider='codex',model=role) for role in ('create','review','expert')}
    options = dict(plan=plan,spec_overrides=dict(targetDuration='story_driven'))
    _, expert = env.new_episode(**options)
    wb.set_cooperation_mode(expert,'expert','advanced')
    run = wb.start_continuous(expert,target_stage='delivery',command_id='pair-expert')
    assert run['state']=='done' and run['choice'] is None, run['reason']
    did = run['cursor']['deliveryId']
    assert wb.verify_delivery(did)['ok']
    source = wb.delivery_view(did)['versions']
    automatic = {r['need_key']:r['adopted_version_id'] for r in wb.asset_worksheet(expert)['rows']}
    assert all(automatic.values()) and len(automatic)==2
    before = len(env.codex.calls)
    _, manual = env.new_episode(**options)
    assert wb.episode_view(manual)['cooperationMode']=='advanced'
    stages = ['story','characters','world','treatment','script','stress','asset_design','plan','prompts','publish']
    mapping, chosen = {}, {}
    for stage in stages:
        wb.open_stage(manual,stage)
        art = env.art(manual,stage)
        raw = json.dumps(wb._continuous_version(source[stage]),ensure_ascii=False)
        for old,new in mapping.items():
            raw = raw.replace(old,new)
        doc = json.loads(raw)
        vid = wb.save_manual(art['id'],None,doc,'pair-'+stage)['versionId']
        if stage in ('story','plan'):
            env.drain(wb.submit_review(vid,'pair-review-'+stage)['runId'])
        result = wb.adopt(art['id'],vid,None,'pair-adopt-'+stage,and_continue=True)
        assert result['adoptedVersionId']==vid
        if stage=='asset_design':
            rows=wb.asset_worksheet(manual)['rows']
            assert {r['need_key'] for r in rows}==set(automatic)
            batch=wb.prepare_asset_batch(manual,{r['need_key']:r['revision'] for r in rows},
                                         'fake-image','64x64','pair-batch',budget_cents=100)
            wb.authorize_batch(batch['batchId'],batch['summaryHash'],'pair-confirm')
            wb.execute_batch(batch['batchId'])
            for row in wb.asset_worksheet(manual)['rows']:
                key=row['need_key']
                assert row['adopted_version_id'] is None
                choice,=row['candidates']
                chosen[key]=dict(versionId=choice,revision=row['revision'])
                mapping[automatic[key]]=choice
            from workbench.errors import Rejected
            with pytest.raises(Rejected,match='身份图须逐张采用'):
                wb.adopt_asset_needs(manual,chosen,'pair-bulk')
            assert all(not r['adopted_version_id'] for r in wb.asset_worksheet(manual)['rows'])
            for key,choice in chosen.items():
                wb.adopt_asset_needs(manual,{key:choice},'pair-select-'+key)
            assert all(r['adopted_by']=='director' and r['adopted_version_id']==chosen[r['need_key']]['versionId']
                       for r in wb.asset_worksheet(manual)['rows'])
    second = wb.deliver(manual,'full','pair-manual')['deliveryId']
    assert wb.verify_delivery(second)['ok']
    pair = [wb.delivery_checklist(e) for e in (expert,manual)]
    assert not any(check['problems'] for check in pair)
    for key in ('segments','promptSegments','durationMs','shots','readableImages'):
        assert pair[0]['evidence'][key]==pair[1]['evidence'][key]
    assert pair[0]['evidence']['durationMs']==8000
    assert all(r.purpose=='review' for r in env.codex.calls[before:])
    assert wb.delivery_view(did)['versions']==source
