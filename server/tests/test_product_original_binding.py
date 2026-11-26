import json

import pytest

from helpers import Env
from workbench.db import connect
from workbench.errors import Rejected
from workbench.images import png_bytes
from test_continuous_wake import run_record


def setup_originals(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    up = wb.register_asset(pid, '商品原图.png', png_bytes(8, 8), 'reference', episode_id=eid, origin='kickoff_reference')['versionId']
    second = wb.register_asset(pid, '另一视角.png', png_bytes(9, 8), 'reference', episode_id=eid)['versionId']
    items = [dict(id='product', kind='prop', title='上传商品基准', description='直接用上传的商品图，不重画',
                  imagePrompt='直接引用商品原图', evidenceStatus='provided', dependsOn=[]),
             dict(id='balls', kind='prop', title='商品中的六颗球', description='球取用同一商品原图',
                  imagePrompt='沿用原图，不重画', evidenceStatus='provided', dependsOn=['product']),
             dict(id='grass', kind='scene', title='空草地', description='无商品的空草地', imagePrompt='空草地', dependsOn=[])]
    with connect(wb.db_path) as db:
        db.execute("INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES('design',?,?, 'asset_design',NULL,1)", (pid,eid))
        db.commit()
    vid = wb.save_manual('design', None, dict(assets=items), 'original-design')['versionId']
    with connect(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id='design'", (vid,))
        wb._sync_asset_needs(db,eid,vid)
        db.commit()
    return env,pid,eid,up,second


def test_provided_product_is_not_implicitly_queued_by_its_nonempty_prompt(tmp_path):
    env,_,eid,_,_ = setup_originals(tmp_path)
    rows={n['need_key']:n for n in env.wb.asset_worksheet(eid)['rows']}
    assert rows['product']['decision']=='pending' and not rows['product']['generation_requested']
    assert rows['balls']['decision']=='pending' and rows['product']['requires_original']
    assert rows['grass']['decision']=='generate' and rows['grass']['generation_requested']


def test_auto_binding_uses_uploads_even_without_any_catalog_products(tmp_path, monkeypatch):
    env,_,eid,up,second=setup_originals(tmp_path)
    wb=env.wb;cid=run_record(env,eid)
    with connect(wb.db_path) as db:
        db.execute("UPDATE asset_need SET decision='text_only' WHERE episode_id=? AND need_key='balls'", (eid,))
        db.commit()
    evidence=[]
    def judge(cid,kind,key,instruction,materials,validate,stage):
        evidence.append(materials)
        assert materials['products']==[]
        assert set(materials['imageIds'])=={up,second}
        invalid={v['key']:dict(productCode=None,decision='generate',reason='不能重画') for v in materials['items']}
        assert validate(invalid)
        answer={v['key']:dict(productCode=None,decision='uploaded_original',sourceVersionIds=[up,second] if v['key']=='product' else [up],reason='同一真实商品原图') for v in materials['items']}
        assert not validate(answer)
        return answer,'basis'
    monkeypatch.setattr(wb,'_continuous_bounded_json',judge)
    wb._image_product_links(cid,eid,wb.asset_worksheet(eid)['rows'])
    rows={n['need_key']:n for n in wb.asset_worksheet(eid)['rows']}
    assert rows['product']['adopted_version_id']==rows['balls']['adopted_version_id']==up
    assert rows['product']['decision']==rows['balls']['decision']=='reuse'
    with connect(wb.db_path) as db:
        assert wb._product_baseline_version_ids(db,eid,code='product')==[up,second]
    assert env.images.sent==0 and len(evidence)==1
    # Re-entry and catalog reuse use the registered originals without another judgment.
    wb._image_product_links(cid,eid,wb.asset_worksheet(eid)['rows'])
    assert len(evidence)==1
    assert wb._image_catalog_reuse(cid,wb._need(eid,'product'))
    assert env.images.sent==0


def test_generated_image_cannot_be_registered_or_adopted_as_uploaded_original(tmp_path):
    env,pid,eid,up,_=setup_originals(tmp_path)
    wb=env.wb
    wrong=wb.register_asset(pid,'AI重画图',png_bytes(10,8),'prop',episode_id=eid,origin='generated')['versionId']
    with pytest.raises(Rejected,match='上传.*原图'):
        wb.use_uploaded_product(eid,'product',[wrong],'wrong-upload')
    need=wb._need(eid,'product')
    with connect(wb.db_path) as db:
        db.execute('INSERT INTO asset_need_candidate VALUES(?,?)',(need['id'],wrong));db.commit()
    with pytest.raises(Rejected,match='生成图'):
        wb.adopt_asset_needs(eid,dict(product=dict(versionId=wrong,revision=need['revision'])),'wrong-adopt')
    chosen=wb.use_uploaded_product(eid,'product',[up],'right-upload')
    assert chosen['versionId']==up
    assert wb.asset_version(up)['sha256']==wb.asset_version(chosen['versionId'])['sha256']


def test_original_is_blocked_at_manual_and_batch_generation_entries(tmp_path):
    env,_,eid,up,_=setup_originals(tmp_path);wb=env.wb
    wb.use_uploaded_product(eid,'product',[up],'bind')
    need=wb._need(eid,'product')
    with pytest.raises(Rejected,match='不能重新生成'):
        wb.set_asset_need(eid,'product',need['revision'],'generate','redraw',prompt='重画商品')
    with connect(wb.db_path) as db:
        db.execute("UPDATE asset_need SET decision='generate',generation_requested=1 WHERE id=?",(need['id'],));db.commit()
    with pytest.raises(Rejected,match='不能重新生成'):
        wb.prepare_asset_batch(eid,dict(product=need['revision']),'fake-image','64x64','legacy-batch')
    assert env.images.sent==0 and not wb.episode_batches(eid)


def test_source_switch_keeps_completed_non_product_materials_and_creative_versions(tmp_path):
    env,pid,eid,up,_=setup_originals(tmp_path);wb=env.wb
    wrong=wb.register_asset(pid,'旧重画商品',png_bytes(10,8),'prop',episode_id=eid,origin='generated')['versionId']
    scene=wb.register_asset(pid,'已完成空草地',png_bytes(11,8),'scene',episode_id=eid,origin='generated')['versionId']
    with connect(wb.db_path) as db:
        db.execute("UPDATE asset_need SET adopted_version_id=? WHERE episode_id=? AND need_key='product'",(wrong,eid))
        db.execute("UPDATE asset_need SET adopted_version_id=?,generation_requested=0 WHERE episode_id=? AND need_key='grass'",(scene,eid));db.commit()
        before=[tuple(r) for r in db.execute('SELECT id,content FROM version')]
    result=wb.use_uploaded_product(eid,'product',[up],'correct')
    assert result['affectedNeeds']==['balls'] and result['affectedVersions']==[]
    assert wb._need(eid,'grass')['adopted_version_id']==scene
    assert next(a for a in wb.episode_assets(eid) if a['id']==wrong)['supersededProductReference']
    assert not next(a for a in wb.episode_assets(eid) if a['id']==up)['supersededProductReference']
    with connect(wb.db_path) as db:
        assert before==[tuple(r) for r in db.execute('SELECT id,content FROM version')]
        assert not db.execute("SELECT 1 FROM impact WHERE episode_id=? AND target_ref='workflow:asset_design' AND state='pending'",(eid,)).fetchone()
