"""Scene identity is inherited from evidence, never from a free-text reference."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_script_image_text import _basis, _card
from workbench import planwriting, scriptlettering, segmentwriting, structure, timeline
from workbench.executors.fake import draft


def test_script_exact_quote_and_ambiguous_quote():
    data = dict(scenes=[dict(id='A', action='挥手。下车。'), dict(id='B', action='挥手。上车。')],
                breakdown=[dict(sourceQuote='下 车。', sceneId='B'), dict(sourceQuote='挥手。'),
                           dict(sourceQuote='挥手。', sceneId='B'), dict(sourceQuote='从未出现')],
                shootingSegments=[dict(action='上车。')])
    structure.normalize_draft('script', data, {}, {})
    assert [x.get('sceneId') for x in data['breakdown']] == ['A', None, 'B', None]
    assert data['shootingSegments'][0]['sceneId'] == 'B'
    assert data['breakdown'][0]['sourceQuote'] == '下 车。'


def test_06_only_one_scene_is_automatic_and_global_scope_stays_global():
    report = dict(issues=[dict(problem='反应慢')], productionNotes=[dict(note='门牌'), dict(sceneIds=[])])
    structure.bind_single_scene(report, dict(scenes=[dict(id='A'), dict(id='B')]))
    assert 'sceneIds' not in report['issues'][0]
    structure.bind_single_scene(report, dict(scenes=[dict(id='B')]))
    assert report['issues'][0]['sceneIds'] == report['productionNotes'][0]['sceneIds'] == ['B']
    assert report['productionNotes'][1]['sceneIds'] == []


def test_07_assigns_unique_lettering_before_save(tmp_path):
    env, eid = _basis(tmp_path)
    card = dict(_card('CLOSED!'), sceneIds=['场01', '场02'])
    card['imageText'][0]['sceneId'] = '场02'
    executor = env.role_executor(eid, 'create', 'asset_design')
    executor.script = [lambda req: draft(req, strategy='lightweight', assets=json.dumps([card]))] * 2
    job = env.wb.create_task(eid, 'asset_design', '按原文制作门牌')
    env.drain(job['runId'])
    assert len([r for r in executor.calls if r.run_id == job['runId']]) == 1
    saved, = env.art(eid, 'asset_design')['versions']
    assert saved['content']['assets'][0]['imageText'] == _card('CLOSED!')['imageText']
    assert env.images.sent == 0


def test_lettering_does_not_guess_on_duplicate_or_missing_source(tmp_path, monkeypatch):
    env, eid = _basis(tmp_path)
    card = _card('CLOSED!')
    card['imageText'][0].pop('sceneId')
    with env.db() as db:
        assert scriptlettering.card_text(db, eid, card)[0]['sceneId'] == '场01'
        monkeypatch.setattr(scriptlettering, 'evidence', lambda *a: dict(
            scenes=[dict(id=k, action='门上写“CLOSED!”') for k in ('场01', '场02')], supplements=[]))
        with pytest.raises(ValueError):
            scriptlettering.card_text(db, eid, card)
        card['imageText'][0]['sceneId'] = '场02'
        assert scriptlettering.card_text(db, eid, card)[0]['sceneId'] == '场02'
        card['imageText'][0]['text'] = 'CLOSED'
        with pytest.raises(ValueError):
            scriptlettering.card_text(db, eid, card)


def test_08_shot_origin_and_resume_use_original_segment():
    specs = [dict(id='SS08', order=1, sceneId='S06', duration_ms=6000, action='挥手。')]
    fields = dict(segments=[dict(id='SS08', strategy='flex', purpose='上车', sceneId='S03')],
                  shots=[dict(segment='SS08', duration_ms=3000, camera='近景', action='挥手',
                              visibleRoles=[], propStates={}, origin=dict(scene=sc, line='挥手。'))
                         for sc in ('S06', 'S03')])
    saved, _ = planwriting.normalize_and_validate_batch(fields, specs, set())
    assert saved['SS08']['segment']['sceneId'] == 'S06'
    assert saved['SS08']['shots'][1]['origin'] == dict(scene='S06', line='挥手。')
    saved['SS08']['shots'][1]['origin']['scene'] = 'S03'
    assembled = planwriting.assemble_full_plan(specs, saved)
    assert assembled['shots'][1]['origin'] == dict(scene='S06', line='挥手。')
    assert saved['SS08']['shots'][1]['origin']['scene'] == 'S03'


def test_09_merged_shots_and_reminders_keep_original_sources():
    script = dict(scenes=[dict(id=s, action=s) for s in ('A','B','C')],
                  shootingSegments=[dict(id='G1',sceneId='A'), dict(id='G2',sceneId='B')])
    shots = [dict(id=s, segment='G1', sourceSegment=g, duration_ms=3000,
                  origin=dict(scene='C', line=s)) for s,g in [('A','G1'),('B','G2')]]
    layout = dict(id='G1', shots=['A','B'], start_ms=0, duration_ms=6000)
    budget, = timeline.script_budget(script,dict(shots=shots),[layout])['segments']
    assert [s['scene'] for s in budget['scenes']] == ['A','B']
    bindings = [dict(sceneId=s['scene'], shots=s['shots']) for s in budget['scenes']]
    entries = [dict(role=k, text=json.dumps(v)) for k,v in [
        ('script_scene_source',dict(segments=dict(G1=bindings),scenes={})),
        ('plan_layout',dict(shots=shots)),
        ('production_notes',[dict(id=s,sceneIds=[s]) for s in ('A','B','C')])]]
    result = segmentwriting.scoped_entries(entries,'G1',dict(refs=[]),layout,shots=shots)
    by_role = {e['role']:json.loads(e['text']) for e in result}
    assert [s['id'] for s in by_role['production_notes']] == ['A','B']
    assert [s['origin']['scene'] for s in by_role['plan_layout']['shots']] == ['A','B']
    assert shots[0]['origin']['scene'] == 'C'


def test_supplement_unique_location_needs_only_content_judgment(tmp_path):
    env = Env(tmp_path)
    case = env.full_episode(segments={'G01':[8000]}, deliver=False)
    wb, eid = env.wb, case['eid']
    content = wb._continuous_version(case['prompts'])
    content['supplements'] = [dict(subject='阿福.动作', statement='阿福推回抽屉', scenes=[])]
    vid, _ = env.save_adopt(eid, 'prompts', content, 'no-scene')
    cid = run_record(env, eid, stage='delivery')
    before = len(env.codex.calls)
    env.codex.script = [lambda req: dict(reply=json.dumps(dict(action='confirm', location='G01',
                                               quote='阿福推回抽屉', reason='本段原句写明')))] * 2
    assert not wb._continuous_confirm_supplements(cid, 'delivery')
    assert not wb._continuous_confirm_supplements(cid, 'delivery')
    assert len(env.codex.calls) == before + 1
    assert wb.production_supplements(eid)[0]['scenes'] == ['场02']
    assert wb._continuous_version(vid) == content
