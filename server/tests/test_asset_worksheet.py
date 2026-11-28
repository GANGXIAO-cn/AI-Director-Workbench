import pytest

from helpers import Env
from workbench.errors import Rejected


def prepare(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode(config="puggy")
    identity = wb.use_fixed_role(eid, "milo", "use-fixed")["versionId"]
    env.adopt_story(eid)
    env.script(eid)
    items = [
        dict(id="milo",kind="character",title="MILO",roleId="milo",stateId="default",imagePrompt="",
             description="复用项目固定身份图",evidenceStatus="verified"),
        dict(id="platform",kind="scene",title="站台",description="空站台",imagePrompt="空站台全景"),
        dict(id="coat",kind="state",title="雨衣",roleId="milo",stateId="wet",description="湿雨衣",
             imagePrompt="湿雨衣正面",dependsOn=["milo","platform"]),
    ]
    env.save_adopt(eid, "asset_design", dict(strategy="lightweight",assets=items),"adopt-worksheet")
    return env, eid, identity, items


def test_adoption_sync_and_revisions(tmp_path):
    env, eid, identity, items = prepare(tmp_path)
    wb = env.wb
    sheet = wb.asset_worksheet(eid)
    assert not sheet["complete"]
    fixed, scene, variant = sheet["rows"]
    assert scene["decision"] == "generate" and scene["generation_requested"]
    assert (fixed["decision"], fixed["adopted_version_id"]) == ("reuse", identity)
    assert variant["depends_on"] == ["milo","platform"]
    replacement = dict(items[1],id="hall",description="空候车厅")
    env.save_adopt(eid, "asset_design", dict(strategy="premium",assets=[items[0],replacement]), "replace-list")
    updated = wb.asset_worksheet(eid)["rows"]
    assert [r["need_key"] for r in updated] == ["milo","hall"]
    assert updated[0]["id"] == fixed["id"] and updated[0]["adopted_version_id"] == identity
    with env.db() as db:
        assert db.execute("SELECT removed FROM asset_need WHERE id=?", (scene["id"],)).fetchone()[0]
    env.save_adopt(eid, "asset_design", dict(strategy="lightweight",assets=items), "restore-list")
    assert wb.asset_worksheet(eid)["rows"][1]["id"] == scene["id"]
    for dependencies in (["unknown"], ["coat"]):
        invalid = dict(strategy="premium",assets=[*items[:2],dict(items[2],dependsOn=dependencies)])
        art = env.art(eid, "asset_design")
        draft = wb.save_manual(art["id"], art["adopted_version_id"], invalid, "bad-"+dependencies[0])
        with pytest.raises(Rejected,match="依赖"):
            wb.adopt(art["id"], draft["versionId"], art["adopted_version_id"], "adopt-"+dependencies[0])


def test_worksheet_batch_receipt_and_explicit_adoption(tmp_path):
    env, eid, identity, items = prepare(tmp_path)
    wb = env.wb
    def rows():
        return {r["need_key"]:r for r in wb.asset_worksheet(eid)["rows"]}
    def decide(key, action, **values):
        return wb.set_asset_need(eid,key,rows()[key]["revision"],action,action+key,**values)
    def batch(key, command):
        return wb.prepare_asset_batch(eid,{key:rows()[key]["revision"]},"fake-image","64x64",command,budget_cents=100)
    def render(key):
        b = batch(key, "prepare-"+key)
        assert rows()[key]["request"]["batchId"] == b["batchId"]
        wb.authorize_batch(b["batchId"],b["summaryHash"],"authorize-"+key)
        wb.execute_batch(b["batchId"])
        data = wb.batch_view(b["batchId"])
        item, = data["spec"]["items"]
        vid, = rows()[key]["candidates"]
        assert item["target"]["needKey"] == key and rows()[key]["adopted_version_id"] is None
        wb.adopt_asset_needs(eid,{key:dict(versionId=vid,revision=rows()[key]["revision"])},"select-"+key)
        return vid, item
    # W-A2: blank reason uses its default; the real image dependency still blocks.
    with pytest.raises(Rejected,match="需要这张参考图"):
        decide("platform","text_only")
    with pytest.raises(Rejected,match="需要这张参考图"):
        decide("platform","text_only",reason="可写在提示词里")
    decide("coat","generate")
    with pytest.raises(Rejected,match="依赖图尚未采用"):
        batch("coat","too-soon")
    decide("platform","generate")
    decide("platform","edit_prompt",prompt="灰墙站台")
    changed = [items[0],dict(items[1],imagePrompt="清晨站台"),items[2]]
    env.save_adopt(eid,"asset_design",dict(strategy="premium",assets=changed),"change-prompt")
    scene = rows()["platform"]
    assert scene["prompt_changed"] and scene["image_prompt"]=="灰墙站台" and scene["source_prompt"]=="清晨站台"
    decide("platform","keep_prompt")
    platform, item = render("platform")
    assert item["prompt"]=="灰墙站台" and item["inputs"]==item["segments"]==[]
    _, item = render("coat")
    assert item["inputs"] == [identity, platform]
    assert wb.asset_worksheet(eid)["complete"]


@pytest.mark.parametrize('change_reference', [False, True])
def test_expert_resumes_pending_image_after_worksheet_revision(tmp_path, change_reference):
    from test_continuous_wake import run_record
    from workbench.images import png_bytes

    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    pid = wb.episode_view(eid)['episode']['project_id']
    platform = wb._need(eid, 'platform')
    old_scene = wb.register_asset(pid, '旧站台', png_bytes(64, 64), 'scene', episode_id=eid)['versionId']
    new_scene = wb.register_asset(pid, '新站台', png_bytes(96, 64), 'scene', episode_id=eid)['versionId']
    with env.db() as db:
        db.executemany('INSERT INTO asset_need_candidate VALUES(?,?)',
                       [(platform['id'], vid) for vid in (old_scene, new_scene)])
    wb.adopt_asset_needs(eid, {'platform': dict(versionId=old_scene, revision=platform['revision'])},
                         'select-original-scene', continuous_id=cid)
    assert wb._image_need_round(cid, wb._need(eid, 'coat')) is None
    old_coat = wb._need(eid, 'coat')['adopted_version_id']
    assert old_coat and env.images.sent == 1

    if change_reference:
        platform = wb._need(eid, 'platform')
        wb.adopt_asset_needs(eid, {'platform': dict(versionId=new_scene, revision=platform['revision'])},
                             'select-replacement-scene', continuous_id=cid)
    coat = wb._need(eid, 'coat')
    wb.set_asset_need(eid, 'coat', coat['revision'], 'generate', 'reopen-coat', continuous_id=cid)
    assert wb._image_need_round(cid, wb._need(eid, 'coat')) is None
    updated = wb._need(eid, 'coat')
    assert old_coat in updated['candidates']
    if change_reference:
        assert env.images.sent == 2 and updated['adopted_version_id'] != old_coat
        last_batch = wb._image_state(cid, 'coat')['batchIds'][-1]
        assert new_scene in wb.batch_view(last_batch)['spec']['items'][0]['inputs']
    else:
        assert env.images.sent == 1 and updated['adopted_version_id'] == old_coat


def test_scene_scopes_follow_later_shot_associations(tmp_path):
    env,eid,_,_ = prepare(tmp_path)
    wb=env.wb
    wb.add_space_item(eid,"出口","出口在柜台左侧","剧本",["场02"],scope="scenes")
    lock, = wb.space_locks(eid)
    assert lock["sceneIds"]==["场02"] and not lock["segments"] and not wb.blocked_segments(eid)
    env.save_adopt(eid,"plan",env.plan86({"G01":[8000]}),"map-scenes")
    assert wb.space_locks(eid)[0]["segments"]==["G01"]
    assert list(wb.blocked_segments(eid))==["G01"]

def test_identity_reuse_rejects_wrong_category_and_role(tmp_path):
    env, eid, identity, _ = prepare(tmp_path)
    wb = env.wb
    fixed = wb.asset_worksheet(eid)["rows"][0]
    with env.db() as db:
        version = wb.asset_version(identity, db)
    with env.db() as db:
        entry = "wrong-kind"
        db.execute("INSERT INTO library_entry(id,project_id,asset_version_id,usage,status,created_at) VALUES(?,?,?,?,?,?)",
                   (entry,version["project_id"],identity,"测试","approved",0))
        db.execute("UPDATE asset SET category='prop' WHERE id=?", (version["asset_id"],))
    with pytest.raises(Rejected, match="类别"):
        wb.set_asset_need(eid,"milo",fixed["revision"],"reuse","reject-category",entry_id=entry)
    with env.db() as db:
        db.execute("UPDATE asset SET category='identity',roles=? WHERE id=?", ('["staff"]',version["asset_id"]))
    with pytest.raises(Rejected, match="角色编号"):
        wb.set_asset_need(eid,"milo",fixed["revision"],"reuse","reject-role",entry_id=entry)


def test_adopted_identity_automatically_follows_visible_roles(tmp_path):
    env, eid, identity, _ = prepare(tmp_path)
    plan = env.plan86({"G01":[8000], "G02":[8000]})
    for index, shot in enumerate(plan["shots"]):
        shot["visibleRoles"] = ["milo"] if index == 0 else []
        shot["propStates"] = {}
    scene = env.image(env.wb.episode_view(eid)["episode"]["project_id"], eid, "空景", "scene")
    plan["shots"][1]["startAssetId"] = scene["versionId"]
    env.save_adopt(eid, "plan", plan, "plan-with-roles")
    matrix = env.wb.cast_matrix(eid)
    assert matrix["roster"]["milo"]["assetVersionId"] == identity
    assert matrix["rows"][0]["cells"]["milo"]["assetVersionId"] == identity
    assert matrix["rows"][0]["cells"]["milo"]["status"] == "ok"
    assert matrix["rows"][1]["cells"]["milo"]["status"] == "absent"
    draft = env.wb.draft_prompts(eid)
    assert identity in [ref["assetVersionId"] for ref in draft["segments"]["G01"]["refs"]]
    assert identity not in [ref["assetVersionId"] for ref in draft["segments"]["G02"]["refs"]]


def test_choose_product_master_replaces_worksheet_image_without_generation(tmp_path):
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    item = dict(id="bag", kind="prop", title="托特包", description="入景商品", imagePrompt="木屋里的托特包")
    env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=[item]), "bag-list")
    for code in ("15", "03"):
        current, = wb.asset_worksheet(eid)["rows"]
        wb.set_asset_need(eid, "bag", current["revision"], "reuse", "pick-"+code, product_code=code)
        master = wb.use_project_product(eid, code, "lookup-"+code)["versionId"]
        updated, = wb.asset_worksheet(eid)["rows"]
        assert updated["adopted_version_id"] == master and master in updated["candidates"]
        assert updated["decision"] == "reuse" and not updated["generation_requested"]
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM image_batch WHERE episode_id=?", (eid,)).fetchone()


def test_reuse_only_design_uses_originals_without_image_requests(tmp_path,monkeypatch):
    from test_continuous_wake import run_record
    env, eid, _, _ = prepare(tmp_path)
    wb = env.wb
    pid = wb.episode_view(eid)['episode']['project_id']
    costume = env.image(pid,eid,'C01服装','costume')['versionId']
    with env.db() as db:
        db.execute("INSERT INTO library_entry(id,project_id,asset_version_id,usage,status,created_at) VALUES(?,?,?,?,?,?)",
                   ('outfit',pid,costume,'owner-home-outfit-c01@v1 · C01服装','approved',0))
    items = [dict(id=r,roleId=r,kind='character',stateId='default',description=r+' 身份原图',evidenceStatus='candidate')
             for r in ('milo','leo','woman')]
    items += [dict(id='outfit',kind='state',roleId='woman',stateId='c01',description='复用 owner-home-outfit-c01@v1，连续服装',
                   evidenceStatus='candidate',dependsOn=['woman']),
              dict(id='notebook',kind='prop',productCode='05',description='目录商品原图',evidenceStatus='planned')]
    design = dict(strategy='lightweight',assets=items)
    with env.db() as db:
        art = dict(db.execute("SELECT * FROM artifact WHERE episode_id=? AND stage='asset_design'",(eid,)).fetchone())
        def errors(extra):
            return wb._content_gate(db,art,dict(design,assets=[*items,extra]))['formatErrors']
        assert errors(dict(id='new',kind='prop',description='需新绘的围栏'))
        assert errors(dict(items[-1],id='missing',productCode='unknown'))
        assert errors(dict(items[-2],id='bad',stateId='c02',libraryEntryId='unknown'))
        assert not errors(dict(items[-2],id='explicit',stateId='other',description='沿用服装原图',libraryEntryId='outfit'))
    env.save_adopt(eid,'asset_design',design,'original-design')
    cid = run_record(env,eid)
    # Stop verification at the handoff to state observation; selection and requests are real worksheet operations.
    monkeypatch.setattr(wb,'_image_fill_records',lambda *args: True)
    for _ in range(2):
        assert wb._continuous_images(cid)
        rows = {r['need_key']:r for r in wb.asset_worksheet(eid)['rows']}
        assert all(r['decision']=='reuse' and not r['generation_requested'] for r in rows.values())
        with env.db() as db:
            fixed = dict(db.execute('SELECT role,asset_version_id FROM fixed_role_asset WHERE episode_id=?',(eid,)))
            for role in ('milo','leo','woman'):
                assert rows[role]['adopted_version_id']==fixed[role]
            selected = wb.asset_version(rows['outfit']['adopted_version_id'],db)
            assert selected['source_version_id']==costume and selected['sha256']==wb.asset_version(costume,db)['sha256']
            assert rows['notebook']['adopted_version_id']==db.execute("SELECT version_id FROM episode_product WHERE episode_id=? AND code='05'",(eid,)).fetchone()[0]
            assert db.execute("SELECT count(*) FROM asset_version WHERE library_entry_id='outfit'").fetchone()[0]==1
        assert not wb.episode_batches(eid) and env.images.sent==0


def test_fixed_role_alias_reuses_project_baseline_instead_of_generating(tmp_path):
    from workbench.images import png_bytes
    from workbench.storage import sha256_bytes
    import json

    asset_root = tmp_path / "series-assets"
    asset_root.mkdir()
    milo_img = png_bytes(64, 64, (230, 160, 40))
    woman_img = png_bytes(64, 64, (200, 90, 90))
    (asset_root / "milo.png").write_bytes(milo_img)
    (asset_root / "woman.png").write_bytes(woman_img)
    (asset_root / "series.md").write_text("series baseline", encoding="utf-8")
    (asset_root / "voice.md").write_text("voice baseline", encoding="utf-8")
    manifest = {
        "assets": [
            {"id": "milo", "name": "MILO", "path": "milo.png", "version": "v2", "sha256": sha256_bytes(milo_img)},
            {"id": "woman", "name": "女主人", "path": "woman.png", "version": "v1", "sha256": sha256_bytes(woman_img)},
        ]
    }
    (asset_root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    env = Env(tmp_path / "wb")
    wb = env.wb
    pid, eid = env.new_episode()
    with env.db() as db:
        prod = {
            "assetRoot": str(asset_root),
            "roleAssets": {
                "manifest": "manifest.json",
                "series": "series.md",
                "voice": "voice.md",
                "roles": ["milo", "woman"],
            },
        }
        db.execute("UPDATE project SET production=? WHERE id=?", (json.dumps(prod, ensure_ascii=False), pid))

    env.adopt_story(eid)
    env.script(eid)
    # Episode characters uses alias id "owner" whose display name matches project fixed role "女主人" (id "woman").
    with env.db() as db:
        ver_id = db.execute("SELECT adopted_version_id FROM artifact WHERE episode_id=? AND stage='characters'", (eid,)).fetchone()[0]
        db.execute(
            "UPDATE version SET content=? WHERE id=?",
            (json.dumps(dict(characters=[
                dict(id="milo", name="MILO", identity="橘猫", goal="占鞋盒", behavior="双足站立", appearance="橘猫"),
                dict(id="owner", name="女主人", identity="年轻女性", goal="试鞋购物", behavior="整理鞋盒", appearance="红发女主人"),
                dict(id="clerk", name="店员", identity="鞋店店员", goal="服务顾客", behavior="递鞋盒", appearance="鞋店店员"),
            ]), ensure_ascii=False), ver_id),
        )
    items = [
        dict(id="milo-identity", kind="character", title="MILO 固定身份图", roleId="milo", stateId="default",
             description="复用项目固定身份图 MILO v2", imagePrompt="复用 MILO 固定身份图"),
        dict(id="owner-identity", kind="character", title="女主人固定身份图", roleId="owner", stateId="default",
             description="复用项目固定身份图 女主人 v1", imagePrompt="生成女主人固定身份图"),
        dict(id="clerk-identity", kind="character", title="店员身份图", roleId="clerk", stateId="default",
             description="鞋店店员", imagePrompt="鞋店店员全身像"),
    ]
    env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=items), "adopt-alias-assets")
    rows = {r["need_key"]: r for r in wb.asset_worksheet(eid)["rows"]}
    milo_row = rows["milo-identity"]
    owner_row = rows["owner-identity"]
    clerk_row = rows["clerk-identity"]
    assert milo_row["decision"] == "reuse" and not milo_row["generation_requested"]
    assert owner_row["decision"] == "reuse" and not owner_row["generation_requested"]
    assert owner_row["adopted_version_id"] is not None
    with env.db() as db:
        fixed = db.execute("SELECT asset_version_id FROM fixed_role_asset WHERE episode_id=? AND role='woman'", (eid,)).fetchone()
        assert fixed and fixed[0] == owner_row["adopted_version_id"]
    # Non-fixed role still goes to generate
    assert clerk_row["decision"] == "generate"
    assert clerk_row["generation_requested"]

    appearance = "按项目标准逐字引用女主人外观。"
    standard = dict(roles=dict(woman=dict(name="女主人", video_zh=appearance)))
    digest = wb.store.put_blob(json.dumps(standard, ensure_ascii=False).encode())
    with env.db() as db:
        db.execute("INSERT INTO episode_source VALUES(?,?,?,?)", (eid, "characterStandard", "characters.json", digest))
    owner_image = owner_row["adopted_version_id"]
    with pytest.raises(Rejected, match="不匹配现行角色基准"):
        wb.set_role_baseline(eid, "owner", milo_row["adopted_version_id"], command_id="wrong-owner-image")
    assert wb.set_role_baseline(eid, "owner", owner_image, command_id="record-owner")["appearance"] == appearance
    assert wb.cast_matrix(eid)["roster"]["owner"]["appearance"] == appearance

