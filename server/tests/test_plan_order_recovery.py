from copy import deepcopy

from workbench.planwriting import shooting_segments
from workbench.shooting import restore_plan_order


def test_scene_local_orders_keep_adopted_script_sequence_and_reuse_all_shots():
    script=dict(shootingSegments=[dict(id=sid,sceneId=scene,order=order,duration_ms=5000)
        for sid,scene,order in [('S01-SEG01','S01',1),('S01-SEG02','S01',2),('S02-SEG01','S02',1)]])
    assert [s['id'] for s in shooting_segments(script)]==['S01-SEG01','S01-SEG02','S02-SEG01']
    plan=dict(notes='保持原稿',segments=[dict(id=sid,order=i,strategy='flex') for i,sid in enumerate(['S01-SEG01','S02-SEG01','S01-SEG02'],1)],
              shots=[dict(id=sid+'_S01',segment=sid,order=i,action='原来的动作 '+sid,duration_ms=5000,startAssetId='真实上传图')
                     for i,sid in enumerate(['S01-SEG01','S02-SEG01','S01-SEG02'],1)])
    before=deepcopy(plan)
    fixed=restore_plan_order(plan,script)
    assert plan==before
    assert [s['id'] for s in fixed['segments']]==[s['id'] for s in script['shootingSegments']]
    assert [s['segment'] for s in fixed['shots']]==[s['id'] for s in script['shootingSegments']]
    strip=lambda rows:{s['id']:{k:v for k,v in s.items() if k!='order'} for s in rows}
    assert strip(fixed['shots'])==strip(plan['shots'])
    assert strip(fixed['segments'])==strip(plan['segments'])
    assert restore_plan_order(fixed,script)==fixed
    assert restore_plan_order(dict(plan,segments=plan['segments'][:-1]),script)==dict(plan,segments=plan['segments'][:-1])
