"""Isolated 07 orders, using the local fake image service."""
import json

from test_imageproof import sample, checks
from test_image_assess import reply
from workbench import imageproof, fixedimage


DETAIL = "MILO：圆脸、琥珀色眼睛，深橘色条纹。穿黄色卫衣，胸前白色MILO字样。"
CHANGE = "双爪戴上蓝手套，额头绑发亮的小手电。"
RAW = "正面全身，浅灰背景。" + DETAIL + CHANGE
ROLE = dict(id="milo", text="胖橘猫，双足直立。", detail=DETAIL)


def test_fixed_state_only_omits_unchanged_qualifiers_in_mixed_sentences():
    standard = dict(id="milo", detail="肥胖橘色虎斑猫，下腹圆鼓，圆脸、腮帮饱满，琥珀色眼睛，粉色鼻头。穿黄色长袖连帽卫衣。")
    raw = ("纸巾口罩上方保留圆润脸颊与凝重微眯的琥珀色眼睛清晰可见。"
           "手套口盖过卫衣袖口，小手电亮白光。蓝色手套脱下，露出橘色猫爪。"
           "长线缠住圆鼓鼓的肚子，黄色卫衣、橘色毛发表面粘着白色棉絮。琥珀色双眼完全露出无遮挡。")
    expected = ("纸巾口罩上方保留脸颊与凝重微眯的眼睛清晰可见。"
                "手套口盖过卫衣袖口，小手电亮白光。蓝色手套脱下，露出猫爪。"
                "长线缠住肚子，卫衣、毛发表面粘着白色棉絮。双眼完全露出无遮挡。")
    assert fixedimage.changes(raw,standard) == expected
    result = fixedimage.render(raw,standard)
    assert result.endswith(expected) and fixedimage.render(result,standard) == result
    assert fixedimage.render(raw,None) == raw


def test_fixed_appearance_filter_protects_lettering_and_prop_features():
    standard = dict(id="leo",detail="精瘦棕灰色虎斑猫，绿色眼睛，额头有深色M形虎斑纹。")
    change = "口罩挂在耳后，露出警觉锐利的绿色眼睛与额头深色M形虎斑纹。"
    protected = '衣服上写着“绿色眼睛”。保留「绿色眼睛」和 "绿色眼睛"。蓝色眼睛贴纸、绿色眼睛图案和绿色眼睛玩偶不变。'
    assert fixedimage.changes(change+protected,standard) == "口罩挂在耳后，露出警觉锐利的眼睛与额头花纹。" + protected
    assert fixedimage.changes("保留绿色口罩，别遮挡蓝色眼睛。",standard) == "保留绿色口罩，别遮挡蓝色眼睛。"


def test_fixed_outfit_keeps_new_clothes_and_lighting_instead_of_repeating_the_portrait():
    detail = "女主人：同一位年轻成年女性，白皙皮肤，铜红色长卷发自然垂过肩背，身材纤细；脸型、五官、发型和发色固定。"
    standard = dict(id="woman", detail=detail)
    head = "角色服装三视图，浅灰背景。人物严格沿用参考图中的同一位年轻成年女性，"
    outfit = "脸型、五官、发型和发色保持不变。敞开穿着浅燕麦色风衣，黑色低跟乐福鞋。"
    printed = "宣传页上印着「白皙皮肤，铜红色长卷发自然垂过肩背，身材纤细，脸型不变」。"
    raw = head + "白皙皮肤，铜红色长卷发自然垂过肩背，身材纤细，" + outfit + printed
    assert fixedimage.changes(raw, standard) == head + outfit + printed
    assert fixedimage.changes("白皙皮肤上有泥点，铜红色长卷发被风吹起。", standard) == "白皙皮肤上有泥点，铜红色长卷发被风吹起。"


def test_old_bilingual_identity_paragraph_and_visible_changes_are_separate():
    original = "MILO: a fat orange tabby with amber eyes and a pink nose. Wears a yellow hoodie."
    standard = dict(ROLE, detailEn=original)
    change = "只增加黄色卫衣下部被河水打湿后的深色布料，衣服不透明、不破损。"
    raw = "正面站姿。固定外观逐字保持：" + original + " " + change
    assert fixedimage.changes(raw, standard) == "正面站姿。只增加卫衣下部被河水打湿后的深色布料，衣服不透明、不破损。"
    assert fixedimage.changes("面具变成琥珀色眼睛，换成黄色卫衣。", standard) == "面具变成琥珀色眼睛，换成黄色卫衣。"
    assert fixedimage.changes("眼睛贴纸上写着「" + original + "」。", standard) == "眼睛贴纸上写着「" + original + "」。"


def setup_role(tmp_path, monkeypatch):
    env, wb, cid, eid = sample(tmp_path)
    monkeypatch.setattr(wb, "_fixed_standards", lambda db, episode, image_prompt="": {"milo": ROLE, "lead": ROLE})
    with env.db() as db:
        pid = db.execute("SELECT project_id FROM episode WHERE id=?", (eid,)).fetchone()[0]
    portrait = env.image(pid, eid, "MILO", "identity")["versionId"]
    with env.db() as db:
        db.execute("INSERT INTO episode_role_baseline VALUES(?,?,?,?)", (eid, "milo", portrait, DETAIL))
        vid = wb._need(eid, "bell")["source_version_id"]
        design = json.loads(db.execute("SELECT content FROM version WHERE id=?", (vid,)).fetchone()[0])
        card = design["assets"][0]
        card.update(kind="state", roleId="lead", stateId="gloves", imagePrompt=RAW)
        db.execute("UPDATE version SET content=? WHERE id=?", (json.dumps(design), vid))
        db.execute("UPDATE asset_need SET kind='state',role_id='lead',state_id='gloves',"
                   "image_prompt=?,source_prompt=? WHERE episode_id=?", (RAW, RAW, eid))
    return env, wb, cid, eid, portrait, card


def test_fixed_order_matches_review_and_sends_portrait_once(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    sent = []
    submit = env.images.submit
    monkeypatch.setattr(env.images, "submit", lambda req: (sent.append(req), submit(req))[1])
    wb._image_generate(cid, wb._need(eid, "bell"))
    assert len(sent) == len(checks(env)) == 1
    text = sent[0]["prompt"]
    assert text == checks(env)[0]["full"]
    assert "严格遵守" in text and "身份原图" in text and CHANGE in text
    assert "正面全身" in text and "胸前白色MILO字样" in text and "全图无字" not in text
    assert "琥珀色" not in text and "深橘色" not in text
    assert len(sent[0]["inputs"]) == 1
    assert wb.batch_view(wb.episode_batches(eid)[0]["id"])["spec"]["items"][0]["inputs"] == [portrait]


def test_fixed_repair_retains_base_and_writer_only_changes_state(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    change = "只把左爪的手套改成蓝色，保留其他部位。"
    env.codex.script = [reply(dict(prompt=change))] * 2
    assert wb._reviewed_image_prompt(cid, eid, "bell", RAW, ["手套颜色"], "局部修图") == change
    with env.db() as db:
        pid = db.execute("SELECT project_id FROM episode WHERE id=?", (eid,)).fetchone()[0]
    base = env.image(pid, eid, "主刀", "state", rgb=(120, 30, 10))["versionId"]
    target = dict(name="主刀", category="state", assetId=wb.asset_version(base)["asset_id"])
    proof = imageproof.ensure(wb, cid, wb._need(eid, "bell"), "以第一张为底图。" + change, repair=True)
    job = wb.create_batch(eid, "fake-image", "edit", [dict(prompt=proof["raw"], inputs=[base, portrait],
                          target=target)], "64x64", command_id="repair", prompt_proofs={"bell": proof})
    item = wb.batch_view(job["batchId"])["spec"]["items"][0]
    assert item["inputs"] == [base, portrait]
    assert item["prompt"] == proof["full"] and change in item["prompt"]
    assert "身份原图" in item["prompt"] and "琥珀色" not in item["prompt"]
    assert not env.images.sent


def test_mixed_legacy_sentence_is_revised_before_send(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    raw = RAW + "白色口罩上方露出警觉的琥珀色眼睛。"
    wb.set_asset_need(eid, "bell", wb._need(eid, "bell")["revision"], "edit_prompt", "legacy", prompt=raw)
    def revise(req):
        assert not env.images.sent
        assert "未复述外观" in req.prompt
        return dict(action="revise", reason="只保留口罩变化和警觉神情，去掉眼睛颜色。")
    def rewrite(req):
        assert not env.images.sent
        assert "不复述原有外观" in req.prompt
        return reply(dict(prompt=CHANGE + "戴白色口罩，神情警觉。"))(req)
    env.codex.image_prompt_script = [revise]
    env.codex.script = [rewrite]
    wb._image_generate(cid, wb._need(eid, "bell"))
    assert len(checks(env)) == 2 and env.images.sent == 1
    text = wb.episode_batches(eid)[0]["spec"]["items"][0]["prompt"]
    assert text == checks(env)[1]["full"]
    assert CHANGE in text and "戴白色口罩，神情警觉" in text and "琥珀色" not in text


def test_nonfixed_or_owned_prop_is_not_a_fixed_role(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    with env.db() as db:
        for other in (dict(card, kind="prop"), dict(card, kind="scene"), dict(card, roleId="visitor")):
            proof = imageproof._proof(wb, db, cid, eid, other, RAW, "")
            assert RAW in proof["full"] and "身份原图" not in proof["full"]
    assert not env.images.sent


def test_prop_only_state_keeps_its_own_reference_at_review_repair_and_dispatch(tmp_path, monkeypatch):
    from test_continuous_images import fixture
    from test_continuous_wake import run_record
    env, eid, original = fixture(tmp_path)
    wb = env.wb
    monkeypatch.setattr(wb, "_fixed_standards", lambda db, episode, image_prompt="": {"afu": ROLE, "milo": ROLE})
    raw = "MILO 的铜铃断成两半，单件特写，无人物。"
    source = dict(id="bell", kind="prop", roleId="afu", title="门铃", description="铜制门铃",
                  sceneIds=["场01"], imagePrompt="铜制门铃")
    broken = dict(source, id="broken", kind="state", stateId="broken", title="断开的门铃",
                  dependsOn=["bell"], imagePrompt=raw)
    design = dict(strategy="lightweight", assets=[source, broken])
    art = env.art(eid, "asset_design")
    vid = wb.save_manual(art["id"], art["adopted_version_id"], design, "owned-object")["versionId"]
    cid = run_record(env, eid, stage="asset_design", progressStage="asset_design")
    # The proposed version is checked before its cards exist in the worksheet.
    proofs = imageproof.for_ruling(wb, cid, eid, dict(id=vid, content=wb._continuous_version(vid)), {})
    proof = proofs["broken"]
    assert "fixedRole" not in proof["context"] and not proof["context"]["roles"]
    assert raw in proof["full"] and "身份原图" not in proof["full"]
    assert "全图无字" in proof["full"] and "胸前" not in proof["full"]
    env.codex.script = [reply(dict(action="adopt", reason="只画门铃，已核对两张卡"))]
    wb._continuous_adopt(cid, "asset_design", vid)
    need = wb._need(eid, "bell")
    with env.db() as db:
        db.execute("INSERT INTO asset_need_candidate VALUES(?,?)", (need["id"], original))
        assert fixedimage.for_need(wb, db, eid, "broken") is None
        item = dict(prompt=raw, inputs=[original], target=dict(needKey="broken", category="state"))
        assert fixedimage.bind(wb, db, eid, item, None) == item
    wb.adopt_asset_needs(eid, {"bell": dict(versionId=original, revision=need["revision"])},
                         "keep-object", continuous_id=cid)
    wb._image_generate(cid, wb._need(eid, "broken"))
    batch, = wb.episode_batches(eid)
    item, = wb.batch_view(batch["id"])["spec"]["items"]
    assert item["inputs"] == [original] and item["prompt"] == proof["full"]
    assert env.images.sent == 1 and not checks(env)
    repair = imageproof.ensure(wb, cid, wb._need(eid, "broken"), "只修断口。", repair=True)
    assert "身份原图" not in repair["full"] and "胸前" not in repair["full"]
    assert env.images.sent == 1 and len(checks(env)) == 1
    # An unchanged dependent keeps its source version when only a parent
    # changes. A role/prop transition still changes the actual order.
    with env.db() as db:
        assert imageproof.valid(wb, db, repair)
        db.execute("UPDATE asset_need SET kind='character' WHERE episode_id=? AND need_key='bell'", (eid,))
        assert fixedimage.for_need(wb, db, eid, "broken") == ROLE
        assert not imageproof.valid(wb, db, repair)
        db.execute("UPDATE asset_need SET kind='prop' WHERE episode_id=? AND need_key='bell'", (eid,))
        assert fixedimage.for_need(wb, db, eid, "broken") is None
        assert imageproof.valid(wb, db, repair)
    assert env.images.sent == 1 and len(checks(env)) == 1


def test_prop_chain_stays_separate_from_a_character_wearing_the_same_item(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    def state(key, deps):
        return dict(card, id=key, stateId=key, dependsOn=deps, imagePrompt="本集状态参考。")
    cards = [state("broken", ["goggles"]), state("dripping", ["broken"]),
             state("wearing", ["identity", "goggles"]), state("wearing-more", ["wearing", "broken"]),
             dict(id="identity", kind="character", roleId="lead", stateId="base", imagePrompt=""),
             dict(id="goggles", kind="prop", roleId="lead", imagePrompt="护目镜。")]
    proofs = imageproof.for_ruling(wb, cid, eid, dict(id="draft", content=dict(assets=cards)), {})
    assert {key for key, p in proofs.items() if p["context"].get("fixedRole")} == {"wearing", "wearing-more"}
    for key in ("goggles", "broken", "dripping"):
        assert "身份原图" not in proofs[key]["full"] and "胸前" not in proofs[key]["full"]
    assert not env.images.sent and not checks(env)


def test_manual_order_keeps_draft_and_only_changes_rendered_prompt(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    wb.set_asset_need(eid, "bell", wb._need(eid, "bell")["revision"], "generate", "manual", prompt=RAW)
    job = wb.prepare_asset_batch(eid, {"bell": wb._need(eid, "bell")["revision"]},
                                 "fake-image", "64x64", "manual-batch")
    item = wb.batch_view(job["batchId"])["spec"]["items"][0]
    assert item["inputs"] == [portrait]
    assert "身份原图" in item["prompt"] and CHANGE in item["prompt"] and DETAIL not in item["prompt"]
    assert "胸前白色MILO字样" in item["prompt"]
    assert wb._need(eid, "bell")["image_prompt"] == RAW
    assert not checks(env) and not env.images.sent


def test_manual_lettering_survives_blanket_ban_and_does_not_override_prop_text(tmp_path, monkeypatch):
    from workbench import imageorder
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    raw = RAW + "手套外盒读作「BLUE」。全图无字。"
    monkeypatch.setattr(imageorder, "guidance", lambda wb, eid: ({}, "\n画面无任何文字。"))
    wb.set_asset_need(eid, "bell", wb._need(eid, "bell")["revision"], "generate", "manual", prompt=raw)
    job = wb.prepare_asset_batch(eid, {"bell": wb._need(eid, "bell")["revision"]},
                                 "fake-image", "64x64", "manual-lettering")
    item, = wb.batch_view(job["batchId"])["spec"]["items"]
    assert item["inputs"] == [portrait] and "imageProof" not in item
    assert item["prompt"].count("胸前白色MILO字样") == 1 and "手套外盒读作「BLUE」" in item["prompt"]
    assert "全图无字" not in item["prompt"] and "画面无任何文字" not in item["prompt"]
    assert wb._need(eid, "bell")["image_prompt"] == raw and not checks(env) and not env.images.sent


def test_new_costume_and_changed_instruction_use_separate_approvals(tmp_path, monkeypatch):
    env, wb, cid, eid, portrait, card = setup_role(tmp_path, monkeypatch)
    need = wb._need(eid, "bell")
    first = imageproof.ensure(wb, cid, need, RAW)
    assert imageproof.ensure(wb, cid, need, RAW) == first and len(checks(env)) == 1
    new = "只换成绿色外套。"
    wb.set_asset_need(eid, "bell", need["revision"], "edit_prompt", "change", prompt=new)
    second = imageproof.ensure(wb, cid, wb._need(eid, "bell"), new)
    assert second["basis"] != first["basis"] and len(checks(env)) == 2
    assert new in second["full"] and CHANGE not in second["full"]
    with env.db() as db:
        costume = dict(card, kind="costume", imagePrompt=new)
        assert "身份原图" in imageproof._proof(wb, db, cid, eid, costume, new, "")["full"]
    assert not env.images.sent
