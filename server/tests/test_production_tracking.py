"""A director can inspect provenance repeatedly without dispatching work or changing a choice."""
import pytest

from test_batch2_local_revision import episode, note_setup
from test_continuous_wake import run_record
from workbench import productionnotes as pn
from workbench.errors import NotFound
from workbench.images import png_bytes


def _counts(env):
    with env.db() as db:
        return ([db.execute('SELECT count(*) FROM ' + t).fetchone()[0]
                 for t in ('command', 'version', 'run', 'ai_decision', 'asset_version')],
                len(env.codex.calls), len(env.ag.calls))


def test_per_requirement_image_evidence_is_read_only_and_bound_to_actual_version(episode):
    env, pid, eid = episode
    wb = env.wb
    base, _, row = note_setup(env, eid)
    key = row['whereIds'][0]
    pending = [dict(row, status='pending', reason=reason, sceneIds=['S01'])
               for reason in ('盘沿托住龙虾', '盘子底部是否完整')]
    assigned = dict(row, owner='plan', status='assigned', reason='接住盘子的动作', whereIds=[])
    design, _ = env.save_adopt(eid, 'asset_design', dict(productionNoteResponses=pending+[assigned]), 'await-image')
    cid = run_record(env, eid, stage='asset_design')

    def select(n):
        vid = wb.register_asset(pid, '餐盘', png_bytes(16,16,(n,0,0)), 'prop', episode_id=eid)['versionId']
        need = wb._need(eid, key)
        with env.db() as db:
            db.execute('INSERT OR IGNORE INTO asset_need_candidate VALUES(?,?)', (need['id'], vid))
        wb.adopt_asset_needs(eid, {key:dict(versionId=vid, revision=need['revision'])},
                             'choose-'+str(n), continuous_id=cid)

    def read():
        before = _counts(env)
        report = wb.production_note_status(eid, design)
        assert report == wb.production_note_status(eid, design)
        assert report['notes'] == wb.production_note_status(eid)['notes']
        assert before == _counts(env)
        assert report['current'] and report['reportNo']
        [note] = report['notes']
        assert note['id'] == 'P01' and note['sceneIds'] == ['S01']
        assert note['items'][-1]['stage'] == 'plan' and note['items'][-1]['reason'] == assigned['reason']
        assert [i['requirement'] for i in note['items'][:2]] == [p['reason'] for p in pending]
        return note['items']

    assert [i['status'] for i in read()] == ['pending','pending','assigned']
    select(80)
    with env.db() as db:
        first, second = pn.context(db,eid)['imageChecks']
    wb._continuous_log(cid,'assets','fill_observation',first['signature'],'盘沿清晰可见',
                       dict(recordKind='verified_image_note'))
    items = read()
    assert [i['status'] for i in items] == ['verified','pending','assigned']
    [image] = items[0]['images']
    assert image['name'] == '餐盘' and image['number'] == 1 and image['adoptedBy'] == 'workbench'
    assert image['sha256'] and image['cardId'] == key and items[0]['whereIds'] == [key]
    assert items[0]['sceneIds'] == ['S01'] and items[0]['versionId'] == design
    wb._continuous_log(cid,'assets','fill_observation',second['signature'],'仅能核对上部',
                       dict(recordKind='image_note_disposition', limitation='底部被遮挡', usage='只拍正面'))
    items = read()
    assert [i['status'] for i in items] == ['verified','limited','assigned']
    assert items[1]['limitation'] == '底部被遮挡' and items[1]['usage'] == '只拍正面'
    old = wb.production_note_status(eid, base)
    assert not old['current'] and [i['status'] for i in old['notes'][0]['items']] == ['linked']
    select(120)
    assert [i['status'] for i in read()] == ['pending','pending','assigned']
    assert not env.codex.calls


def test_director_delivery_uses_frozen_materials_exclusively(episode):
    env, _, eid = episode
    wb = env.wb
    wb.add_decision(eid, '保留门锁声', 'script', 'episode', [], 'before')
    env.drain(wb.create_task(eid, 'plan', '完成镜头方案')['runId'])
    version = env.art(eid, 'plan')['versions'][-1]
    wb.add_decision(eid, '下一稿保持停顿', 'plan', 'episode', [], 'after')
    before = _counts(env)
    result = wb.production_note_status(eid, version['id'])
    assert [(d['text'],d['provided']) for d in result['decisions']] == [('保留门锁声',True),('下一稿保持停顿',False)]
    assert before == _counts(env)
    _, other = env.new_episode(name='独立剧集')
    with pytest.raises(NotFound):
        wb.production_note_status(other, version['id'])
