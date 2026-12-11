"""Local handling must precede AI correction and never make an editorial choice."""
import json

import pytest

from test_planwriting import make_shooting_episode
from workbench import structure, workflow, videoplan
from workbench.executors.fake import draft, sections
from workbench.stages import normalize
from workbench.storycheck import cast_records
from workbench.segmentwriting import segment_map


def test_new_rows_and_frozen_keys():
    cast = '|角色ID|身份与作用|独立身份基准|\n|---|---|---|\n|MILO_CAT|MILO_CAT 主角|需要|'
    assert cast_records(structure.cast_table(cast))['milo-cat']['description']=='MILO_CAT 主角'
    for stage,field,prefix in [('characters','characters','role-'),('world','rules','W'),('treatment','scenes','S')]:
        doc = {field:[{},dict(id=prefix+'01')]}
        structure.normalize_draft(stage,doc,{}, {})
        assert [r['id'] for r in doc[field]]==[prefix+'02',prefix+'01']
    script = dict(scenes=[dict(heading='门厅')],shootingSegments=[dict(id='seg-01'),dict(id='seg-01')])
    structure.inherit_scenes(script['scenes'],[dict(id='entry',heading='门厅')])
    structure.normalize_draft('script',script,{}, {})
    assert [r['id'] for r in script['shootingSegments']]==['seg-01','seg-02']
    assert [(r['sceneId'],r['order']) for r in script['shootingSegments']]==[('entry',1),('entry',2)]
    report = dict(issues=[dict(problem='动机不清')],options=[dict(proposal='补一句')],productionNotes=[dict(note='门向外开')])
    structure.normalize_draft('stress',report,{}, {})
    assert report['options'][0]['issueId']==report['issues'][0]['id']=='I01'
    assert report['productionNotes'][0]['id']=='P01'
    assert normalize('script','notes','["一","二"]')=='一\n二'
    assert normalize('script','scenes','```json\n[{"action":"开门"}]\n```')==[dict(action='开门')]


def test_asset_inventory_is_bound_once_without_redraw(tmp_path):
    env,pid,eid=make_shooting_episode(tmp_path,[dict(id='SEG01',order=1,sceneId='S01',duration_ms=5000,action='进门')],initial_assets=False)
    wb=env.wb
    wb.set_optional_stage(eid,'stress',True,'本次验证素材收稿')
    wb.open_stage(eid,'asset_design')
    original=env.image(pid,eid,'玄关','scene')['versionId']
    with env.db() as db:
        db.execute("INSERT INTO library_entry(id,project_id,asset_version_id,usage,status,created_at) VALUES(?,?,?,?,?,?)",
                   ('private-hallway-id',pid,original,'hallway@v1 · 玄关','approved',0))
    def write(req):
        inventory=json.loads(sections(req.prompt)['asset_inventory'])
        assert 'private-hallway-id' not in str(inventory)
        ref,=[r['libraryRef'] for r in inventory['library'] if r['name']=='玄关']
        return draft(req,strategy='lightweight',assets=[
            dict(kind='scene',description='沿用玄关',libraryRef=ref,evidenceStatus='candidate',imagePrompt=''),
            dict(kind='prop',roleId='milo',stateId='default',description='小垫子',imagePrompt='蓝垫子'),
            dict(kind='prop',roleId='milo',stateId='default',description='篮子',imagePrompt='竹篮')])
    env.codex.script=[write]
    job=wb.create_task(eid,'asset_design','按采用稿整理素材清单',command_id='inventory')
    env.drain(job['runId'])
    with env.db() as db:
        run=db.execute('SELECT * FROM run WHERE id=?',(job['runId'],)).fetchone()
        assert run['status']=='succeeded',run['diagnostic']
        assert run['format_attempts']==0
        row,=db.execute('SELECT content FROM version WHERE source_run_id=?',(job['runId'],))
    cards=json.loads(row[0])['assets']
    assert cards[0]['libraryEntryId']=='private-hallway-id' and 'libraryRef' not in cards[0]
    assert len({r['id'] for r in cards})==3
    assert len(env.codex.calls)==1 and env.images.sent==0
    assert not env.art(eid,'asset_design')['adopted_version_id']


def test_wrong_identity_and_ambiguous_reference_stay_blocked():
    cards=[dict(kind='state',roleId='milo',stateId='wet',description='湿',imagePrompt='湿毛',id=k) for k in ('A','B')]
    assert '同一角色的状态编号须唯一' in workflow.check('asset_design',dict(assets=cards,strategy='lightweight'))
    inv=structure.inventory_for_writer(dict(library=[dict(usage='hall@v1') for _ in range(2)]))
    assert {r['libraryRef'] for r in inv['library']}=={'library:1','library:2'}
    assert structure.complete_reply('{"changes":', 'draft', ('assets',)) is None
    assert structure.complete_reply('{"changes":[1]} {"changes":[2]}','draft', ('assets',)) is None


def test_scoped_shot_and_segment_are_not_interchangeable():
    patch=dict(shots=[dict(action='开门')])
    structure.normalize_draft('plan',patch,dict(shots=[dict(id='H1')]),dict(planShotFields={'H1':['action']}))
    assert patch['shots']==[dict(id='H1',action='开门')]
    for shape in ([dict(txt='原文')],dict(S=[dict(txt='原文',id='S')]),dict(txt='原文')):
        assert segment_map(shape,'S')=={'S':dict(txt='原文')}
    for shape in (dict(X=dict(txt='其他段')),dict(S=[dict(id='X',txt='其他段')]),[dict(txt='a'),dict(txt='b')]):
        with pytest.raises(ValueError):
            segment_map(shape,'S')


def test_delivery_and_edit_targets_use_only_frozen_coordinates():
    windows=[dict(segment='A',at='00:00–00:05'),dict(segment='B',at='00:05–00:10')]
    records=[dict(segment='A'),dict(at=windows[1]['at']),dict(segment='C'),{}]
    structure.bind_windows(records,windows)
    assert records==[*windows,dict(segment='C'),{}]
    row=dict(decision='独立生成',reason='没有前段',dependencies=[])
    valid,errors=videoplan.checked_decisions({'A':[]},{'shots':[]},[row])
    assert not errors and valid['A']['target']=='A' and 'target' not in row
    assert videoplan.checked_decisions({'A':[]},{'shots':[]},[dict(row,target='X')])[1]
    assert videoplan.checked_decisions({'A':[],'B':[]},{'shots':[]},[row,row])[1]
    edits=[{},dict(shot='03'),dict(shot=4)]
    structure.bind_edit_shots(edits,{3})
    assert edits==[dict(shot=3),dict(shot=3),dict(shot=4)]
    cuts=[dict(start=1,end=2),dict(segment='B')]
    structure.bind_unique(cuts,'segment',['A'])
    assert cuts==[dict(segment='A',start=1,end=2),dict(segment='B')]
