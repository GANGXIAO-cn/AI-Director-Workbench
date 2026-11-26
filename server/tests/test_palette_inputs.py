import json
from hashlib import sha256

import pytest
from helpers import Env
from workbench.errors import Conflict, Rejected
from workbench.palette_inputs import IMAGE, VIDEO, LEGACY_IMAGE, snapshot_inputs, stage_card


def test_directory_reselection_and_actual_stage_inputs(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    env.adopt_story(eid)
    env.script(eid)
    env.save_adopt(eid, "plan", env.plan86({"G01":[8000]}))
    library = tmp_path/"mounted"
    root = library/"导演卡"
    palette = root/"assets/color_palettes/palette.json"
    palette.parent.mkdir(parents=True)
    palette.write_text(json.dumps(dict(director=dict(id="001",name_zh="测试导演",name_en="Director",category="测试"),
                                       palette=dict(primary=[dict(name_zh="夜蓝",hex="#102030",ratio=.4)],
                                                    emotional=[dict(hex="#BB2211",emotion="警觉")]))))
    body = root/"色卡主文档.md"
    body.write_text("## 核心风格一句话\n> 冷光构图\n## 色板\n### 光影特征\n- 柔光\n---\n## 其他\n无关文字")
    (root/"prompts").mkdir()
    (root/IMAGE).write_text("## 一、通用描述段（整段复制）\n```text\n冷色窗光，空间留白。\n```\n无关示例")
    (root/VIDEO).write_bytes("## 三、Seedance 2.0\r\n无关说明\r\n## 四、MiniMax H3（海螺）\r\n```text\r\nH3 参考\r\n时间窗\r\n```\r\n## 五、Runway".encode())
    wb.mount_resource("palette",str(library))
    old = wb.save_palettes(pid,["001"], expected_hashes=[])[0]
    batch = wb.create_batch(eid,"fake-image","generate",
                            [dict(prompt="站台雨棚", inputs=[], target=dict(name="雨棚", category="scene"))], size="64x64",command_id="light-before")
    spec = wb.batch_view(batch["batchId"])["spec"]
    assert "柔和光影过渡" in spec["items"][0]["prompt"] and "画面留白" in spec["items"][0]["prompt"]
    assert "无关" not in spec["items"][0]["prompt"] and "videoSource" not in spec["palettes"][0]
    body.write_text(body.read_text().replace("柔光","硬光"))
    renewed = wb.save_palettes(pid,["001"],expected_hashes=[old["sha256"]])[0]
    assert "清晰光影边界" in renewed["visual"] and "柔和光影过渡" not in renewed["visual"]
    assert "40%" in renewed["visual"] and "#BB2211" in renewed["visual"] and '警觉' not in renewed['visual']
    assert renewed["sha256"]!=old["sha256"] and renewed["fileHashes"][body.name]==sha256(body.read_bytes()).hexdigest()
    with pytest.raises(Conflict):
        wb.save_palettes(pid,[],expected_hashes=[old["sha256"]])
    task = wb.create_task(eid,"prompts","按本集要求起草")
    manifest = wb.run_manifest(task["runId"])["manifest"]
    entry, = [i for i in manifest["inputs"] if i["role"]=="visual_reference"]
    actual = json.loads(wb.store.read_blob(entry["sha256"]))
    assert '既定分镜' in actual['video'] and 'H3 参考' not in actual['video']
    assert entry['paletteSource']['videoSource']['firstLine']==5
    assert "image" not in actual and "imageSource" not in actual and "清晰光影边界" in actual["visual"]
    assert "柔和光影过渡" in wb.batch_view(batch["batchId"])["spec"]["palettes"][0]["visual"]
    (root/VIDEO).write_text("## 三、Seedance 2.0\n无 H3 样本")
    latest=wb.save_palettes(pid,["001"])[0]
    assert latest['projectionVersion']==3 and '无 H3 样本' not in latest['video']


def test_custom_image_before_and_after_format_update(tmp_path):
    env = Env(tmp_path)
    pid, _ = env.new_episode()
    wb = env.wb
    sample = "用户写的光线。\n"*230
    cid = wb.add_palette("手写色卡","倾斜构图",["#ABBCCD"],sample,"手写视频")["id"]
    fresh = wb.save_palettes(pid,[cid])[0]
    assert sample not in fresh['image'] and fresh["imageSource"]["path"]==IMAGE
    assert '斜线布局' in fresh['visual']
    root = wb.store.root/"director-palettes"/cid
    (root/IMAGE).rename(root/LEGACY_IMAGE)
    old = wb.save_palettes(pid,[cid])[0]
    assert sample not in old['image'] and old["imageSource"]["path"]==LEGACY_IMAGE
    assert old['video']!='手写视频' and '既定分镜' in old['video']


def test_real_duncan_card_transmits_visual_parameters_without_sci_fi_content():
    from pathlib import Path
    from zipfile import ZipFile
    with ZipFile(Path(__file__).resolve().parents[2]/'resources/导演色卡.zip') as archive:
        prefix=next(n.rsplit('/assets/',1)[0] for n in archive.namelist() if '/035_' in n and n.endswith('/palette.json'))
        raw=json.loads(archive.read(prefix+'/assets/color_palettes/palette.json'))
        card=dict(id='035',name='邓肯·琼斯',source=prefix,palette=raw['palette'],summary='月球基地里的时间循环',
                  body=archive.read(prefix+'/色卡主文档.md').decode('utf-8-sig'),
                  prompts={path:archive.read(prefix+'/'+path).decode('utf-8-sig') for path in [IMAGE,VIDEO]})
    frozen=dict(card,**snapshot_inputs(card))
    for stage in ['assets','prompts']:
        payload=stage_card(frozen,stage,for_model=True)
        text=json.dumps(payload,ensure_ascii=False)
        for forbidden in ['科幻','月球','月基','舱门','监视器','宇航员','时间循环','邓肯','［主体］','工业冷感']:
            assert forbidden not in text
        assert '#1A2535' in text and '冷色影调' in text and '对称布局' in text
        assert '商品本色和结构' in text and 'projectionVersion' in payload
    assert stage_card(frozen,'assets')['name']=='邓肯·琼斯'


def test_legacy_frozen_card_is_projected_without_mutating_original_or_enabling_negative_examples():
    import copy
    legacy=dict(id='035',name='旧卡',source='科幻/月球基地',snapshotVersion=2,
                visual='月基深灰蓝 #1A2535（32%）；太空舱，低饱和科幻',
                image='宇航员坐在舱门旁，避免高饱和，胶片颗粒，对称构图；添加 TIME REPEAT 文字。',
                video='月球基地里缓慢推轨，时间循环。')
    before=copy.deepcopy(legacy)
    for stage in ['assets','prompts']:
        result=stage_card(legacy,stage,for_model=True)
        text=json.dumps(result,ensure_ascii=False)
        assert '宇航员' not in text and '月球' not in text and 'TIME REPEAT' not in text and '推轨' not in text
        assert '低饱和' in text and '高饱和' not in result['styleParameters']['lighting']
        assert '轻微胶片颗粒' in text and '对称布局' in text
    assert legacy==before


def test_actual_image_batch_uses_safe_projection_for_legacy_selection(tmp_path):
    env=Env(tmp_path);wb=env.wb;_,eid=env.new_episode()
    legacy=dict(id='035',name='邓肯·琼斯',source='科幻/月球基地',sha256='old-frozen-hash',
                visual='月基深灰蓝 #1A2535（32%），冷调科幻，对称构图',
                image='创建宇航员站在舱门前的电影画面，显示 TIME REPEATS，低饱和。',video='太空舱内缓慢推轨。')
    wb.put_setting(f'palette:{eid}:assets',dict(mode='custom',cards=[legacy]))
    batch=wb.create_batch(eid,'fake-image','generate',
        [dict(prompt='周末下午，公园空草地；无角色，无文字。',inputs=[],target=dict(name='公园草地',category='scene'))],
        size='64x64',command_id='safe-style')
    spec=wb.batch_view(batch['batchId'])['spec'];actual=spec['items'][0]['prompt']
    for word in ['科幻','月基','太空','宇航员','舱门','TIME REPEATS','缓慢推轨']:
        assert word not in actual
    assert actual.startswith('周末下午，公园空草地') and '#1A2535' in actual and '对称布局' in actual
    assert spec['palettes'][0]['name']=='邓肯·琼斯' and spec['palettes'][0]['source']=='科幻/月球基地'
    assert wb.get_setting(f'palette:{eid}:assets')['cards']==[legacy]
    assert env.images.sent==0


def test_palette_provenance_is_frozen_outside_model_text(tmp_path):
    from workbench.storage import Store
    from workbench.prompts import prompt_from
    store=Store(tmp_path/'data')
    legacy=dict(id='035',name='邓肯·琼斯',source='科幻/月球基地',sha256='source-digest',
                visual='月基深灰蓝 #1A2535，冷调科幻',image='宇航员站在舱门前。',video='月球基地。')
    source=stage_card(legacy,'prompts')
    entry=dict(role='visual_reference',name='本集视觉参数 1',text=json.dumps(stage_card(legacy,'prompts',for_model=True),ensure_ascii=False),paletteSource=source)
    _,path=store.freeze('style-test',dict(stage='prompts'),[entry])
    manifest,_=store.load_manifest(path)
    assert manifest['inputs'][0]['paletteSource']==source
    prompt=prompt_from(store.manifest_texts(manifest),'按既定分镜写提示词','create')
    assert '月球' not in prompt and '宇航员' not in prompt and '邓肯' not in prompt
    assert '#1A2535' in prompt and '冷色影调' in prompt
