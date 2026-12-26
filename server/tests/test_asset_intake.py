"""07 checks the received cards together, but only requests changes at their source."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_imageproof import checks
from test_saved_reply_resume import resume_queue
from workbench import imageproof, worksheet
from workbench.executors.fake import draft


def basis(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    scenes = [dict(id=f"S{i:02}", heading=f"家里 第{i}场",
                   action="两块牌分别写着“KEEP”和“DONATE”。" +
                   (("灯灭" if i == 9 else "灯亮") + "，猫垫灯面印有“WARM”。"
                    if i in (1, 3, 4, 9) else "整理衣服。")) for i in range(1, 10)]
    env.save_adopt(eid, "script", dict(scenes=scenes))
    env.wb.set_optional_stage(eid, "stress", True, "跳过 06")
    env.wb.open_stage(eid, "asset_design")
    env.wb.set_cooperation_mode(eid, "expert", "advanced")
    return env, eid


def prop(key, **changes):
    return dict(dict(id=key, kind="prop", title=key, description=f"{key}原始描述",
                     imagePrompt=f"{key}正视图", dependsOn=[]), **changes)


def pads():
    cards = [prop(f"物件{i}") for i in range(1, 19)]
    for n, key, ids, state in [(9, "off", [1, 2, 8, 9], "灯灭待机"), (10, "on", [1, 3, 4], "红灯常亮")]:
        cards[n] = prop(key, sceneIds=[f"S{i:02}" for i in ids], title="电热猫垫",
                        imageText=[dict(object="猫垫灯面", position=state, text="WARM")])
    return cards


def patch(key, sid, index=1):
    return dict(id=key, imageText=[dict(index=index, sceneId=sid)])


def receive(env, eid, cards, correction, *, document=False):
    executor = env.role_executor(eid, "create", "asset_design")
    executor.strict_schema = not document

    def answer(fields):
        return lambda req: fields if document else draft(req, **fields)

    executor.script = [answer(dict(strategy="lightweight", notes="保留这条备注", assets=cards)),
                       answer(correction)]
    rid = env.wb.create_task(eid, "asset_design", "写本集素材")["runId"]
    env.drain(rid)
    calls = [r for r in executor.calls if r.run_id == rid]
    folder = env.wb.store.run_dir(rid)
    return rid, calls, folder


def receipt(folder, attempt):
    return json.loads((folder / f"validation-attempt-{attempt}.json").read_bytes())


@pytest.mark.parametrize("document", [False, True])
def test_e80_correct_only_the_two_citations_out_of_order(tmp_path, document):
    env, eid = basis(tmp_path)
    rid, calls, folder = receive(env, eid, pads(), dict(assets=[patch("on", "S03"), patch("off", "S09")]),
                                 document=document)
    assert [r.attempt for r in calls] == [1, 2]
    first = receipt(folder, 1)
    assert len(first["problems"]) == 2
    assert "S01、S09" in first["problems"][0] and "S01、S03、S04" in first["problems"][1]
    assert first["assetCheck"]["received"] == first["assetCheck"]["checked"] == 18
    assert "expected" not in first["assetCheck"]
    prompt = calls[1].prompt
    assert all(x in prompt for x in ("灯灭待机", "红灯常亮", "WARM", "S01、S09", "S01、S03、S04"))
    assert all(x not in prompt for x in ("完整修正版", "物件18", "保留这条备注"))
    assert not calls[1].images and not receipt(folder, 2)["problems"]
    version, = env.art(eid, "asset_design")["versions"]
    expected = pads()
    expected[9]["imageText"][0]["sceneId"] = "S09"
    expected[10]["imageText"][0]["sceneId"] = "S03"
    assert version["content"] == dict(strategy="lightweight", notes="保留这条备注", assets=expected)
    assert not env.art(eid, "asset_design")["adopted_version_id"] and not env.images.sent
    with env.db() as db:
        assert tuple(db.execute("SELECT status,format_attempts FROM run WHERE id=?", (rid,)).fetchone()) == ("succeeded", 1)


@pytest.mark.parametrize("other,extra,why", [
    ([], {}, "on"),
    ([patch("on", "S09")], {}, "S01、S03、S04"),
    ([patch("on", "S03"), patch("on", "S01")], {}, "重复"),
    ([patch("on", "S03")], {"notes": "篡改备注"}, "notes"),
    ([dict(patch("on", "S03"), imagePrompt="篡改画面")], {}, "imagePrompt"),
    ([patch("wrong", "S01")], {}, "wrong"),
])
def test_incomplete_or_unauthorized_correction_preserves_progress(tmp_path, other, extra, why, legacy_text_snapshot):
    env, eid = basis(tmp_path)
    rid, calls, folder = receive(env, eid, pads(), dict(assets=[patch("off", "S09"), *other], **extra))
    second = receipt(folder, 2)
    assert why in " ".join(second["problems"])
    assert "物件18" not in str(second["problems"]) and "灯灭待机" not in str(second["problems"])
    kept = json.loads((folder / "failed-result.json").read_bytes())
    fields = {c["field"]: c["value"] for c in kept["changes"]}
    assert fields["notes"] == "保留这条备注"
    cards = json.loads(fields["assets"])
    assert len(cards) == 18 and cards[9]["imageText"][0]["sceneId"] == "S09"
    assert cards[10]["imagePrompt"] == "on正视图"
    env.drain(rid)
    assert len(calls) == 2 and not env.art(eid, "asset_design")["versions"] and not env.images.sent
    with env.db() as db:
        assert db.execute("SELECT format_attempts FROM run WHERE id=?", (rid,)).fetchone()[0] == 1


def test_e73_separate_two_sides_and_another_card(tmp_path):
    env, eid = basis(tmp_path)
    off, on = pads()[9:11]
    off["imageText"].append(dict(off["imageText"][0], position="反面"))
    sides = [patch("off", "S01", 2)["imageText"][0], patch("off", "S09")["imageText"][0]]
    _, calls, folder = receive(env, eid, [off, on], dict(assets=[dict(id="off", imageText=sides), patch("on", "S04")]))
    assert len(receipt(folder, 1)["problems"]) == 3 and len(calls) == 2
    version, = env.art(eid, "asset_design")["versions"]
    assert [r["sceneId"] for c in version["content"]["assets"] for r in c["imageText"]] == ["S09", "S01", "S04"]
    assert not env.images.sent


def test_e80_resume_after_response_before_merge(tmp_path, monkeypatch):
    env, eid = basis(tmp_path)
    wb = env.wb
    original = wb._capture_attempt_reply

    class Interrupted(BaseException):
        pass

    def interrupt(rid, outcome, attempt):
        raw = original(rid, outcome, attempt)
        if attempt == 2:
            raise Interrupted
        return raw

    with monkeypatch.context() as m:
        m.setattr(wb, "_capture_attempt_reply", interrupt)
        with pytest.raises(Interrupted):
            receive(env, eid, pads(), dict(assets=[patch("off", "S01"), patch("on", "S04")]))
    with env.db() as db:
        rid, = db.execute("SELECT id FROM run WHERE purpose='create' ORDER BY created_at DESC LIMIT 1").fetchone()
        wb._finish(rid, "failed", reason="已收到回包，入库完成前服务中断", attempts=1, db=db)
    assert not env.art(eid, "asset_design")["versions"]
    content = resume_queue(env, eid, rid, "asset_design", monkeypatch)
    assert len(content["assets"]) == 18 and content["assets"][10]["imageText"][0]["sceneId"] == "S04"
    assert len([c for e in wb.executors.values() for c in e.calls if c.run_id == rid]) == 2
    assert not env.images.sent


def test_e74_one_instruction_all_sources_and_exact_approved_send(tmp_path, monkeypatch):
    env, eid = basis(tmp_path)
    wb = env.wb
    cards = [prop(text, imageText=[dict(sceneId=f"S{i:02}", object="标牌", position="正面居中", text=text)
                                  for i in range(1, count + 1)]) for text, count in (("KEEP", 9), ("DONATE", 8))]
    env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=cards))
    cid = run_record(env, eid, stage="asset_design", progressStage="asset_design")
    sent = []
    submit = env.images.submit

    def capture(req):
        sent.append(req["prompt"])
        return submit(req)

    monkeypatch.setattr(env.images, "submit", capture)
    for card in cards:
        wb._image_generate(cid, wb._need(eid, card["id"]))
    reviews = checks(env)
    assert len(reviews) == len(sent) == 2
    for card, review, actual in zip(cards, reviews, sent):
        assert review["specified"] == card["imageText"]
        assert review["full"] == actual and actual.count(f"只写「{card['id']}」") == 1
    first = cards[0]["imageText"][0]
    different = [dict(first, position="反面"), dict(first, object="门牌")]
    assert imageproof._lettering(dict(reviews[0], specified=cards[0]["imageText"] + different), "").count("只写「KEEP」") == 3


def test_missing_field_and_graph_faults_are_independent(tmp_path):
    env, eid = basis(tmp_path)
    cards = [prop("杯子", description=""), prop("架子", dependsOn=["底座"]),
             prop("绳结", dependsOn=["挂钩"]), prop("挂钩", dependsOn=["绳结"]), prop("灯", dependsOn=["挂钩"])]
    fixed = [dict(id="杯子", description="白瓷杯"), dict(id="绳结", dependsOn=[]), dict(id="架子", dependsOn=[])]
    _, calls, folder = receive(env, eid, cards, dict(assets=fixed))
    first = receipt(folder, 1)
    assert len(first["problems"]) == 3
    assert all(x in calls[1].prompt for x in ("杯子", "description", "底座", "挂钩", "绳结", "循环"))
    assert "灯" not in calls[1].prompt and "灯" in str(first["assetCheck"]["waiting"])
    version, = env.art(eid, "asset_design")["versions"]
    saved = version["content"]["assets"]
    assert saved[3:] == cards[3:] and saved[0]["description"] == "白瓷杯"
    assert not env.images.sent


@pytest.mark.parametrize("reverse", [False, True])
def test_true_cycles_and_ambiguous_references(reverse):
    cards = [prop(k, dependsOn=d) for k, d in [
        ("A", ["B", "B", "missing"]), ("B", ["A"]), ("C", ["A"]), ("D", ["C"]),
        ("E", ["F"]), ("F", ["E"]), ("G", ["G"]), ("H", ["I"]), ("I", []), ("I", ["H"])]]
    errors = worksheet.dependency_errors(cards[::-1] if reverse else cards)
    groups = [x.partition("：")[2] for x in errors if "循环" in x]
    assert len(groups) == 2
    assert {frozenset(x for x in "ABCDEFGHI" if x in group) for group in groups} == {frozenset("AB"), frozenset("EF")}
    assert all(any(x in error for error in errors) for x in ("重复依赖", "missing", "自身", "指向不明", "唯一"))


def test_director_switch_reuses_the_one_verified_citation(tmp_path, legacy_text_snapshot):
    env, eid = basis(tmp_path)
    rid, _, folder = receive(env, eid, pads(), dict(assets=[patch("off", "S09")]))
    assert "on" in str(receipt(folder, 2)["problems"])
    wb = env.wb
    retry = wb.retry_run(rid, provider="antigravity", command_id="switch-07")["runId"]
    executor = wb.executors["antigravity"]
    executor.script = [lambda req: draft(req, assets=[patch("on", "S04")])]
    env.drain(retry)
    request, = [req for req in executor.calls if req.run_id == retry]
    assert "红灯常亮" in request.prompt and "灯灭待机" not in request.prompt and "物件18" not in request.prompt
    version, = env.art(eid, "asset_design")["versions"]
    assert [v["imageText"][0]["sceneId"] for v in version["content"]["assets"][9:11]] == ["S09", "S04"]
    assert not env.images.sent


def test_new_director_version_wins_while_the_patch_is_in_flight(tmp_path, monkeypatch):
    env, eid = basis(tmp_path)
    wb = env.wb
    original = wb._capture_attempt_reply

    def switch(rid, outcome, attempt):
        raw = original(rid, outcome, attempt)
        if attempt == 2:
            art = env.art(eid, "asset_design")
            wb.save_manual(art["id"], None, dict(strategy="lightweight", assets=[prop("导演的新卡")]), "manual")
        return raw

    monkeypatch.setattr(wb, "_capture_attempt_reply", switch)
    rid, calls, _ = receive(env, eid, pads(), dict(assets=[patch("off", "S09"), patch("on", "S03")]))
    version, = env.art(eid, "asset_design")["versions"]
    assert version["content"]["assets"] == [prop("导演的新卡")]
    with env.db() as db:
        assert not db.execute("SELECT 1 FROM version WHERE source_run_id=?", (rid,)).fetchone()
    assert len(calls) == 2 and not env.images.sent


def test_missing_and_duplicate_named_cards_do_not_override_each_other():
    from workbench.manuscriptscope import merge, MissingTargets
    original = dict(strategy="lightweight", assets=[prop(k) for k in "甲乙丙"])
    returned = [dict(id=k, description=k + "新说明") for k in "甲甲丙"]
    with pytest.raises(MissingTargets) as caught:
        merge("asset_design", original, dict(assets=list("甲乙丙")), dict(assets=returned))
    assert "重复：甲" in str(caught.value) and "未收到点名条目：乙" in str(caught.value)
    completed, candidate = caught.value.completed("asset_design", original)
    assert completed == dict(assets=[returned[-1]])
    assert candidate["assets"][:2] == original["assets"][:2]


def test_system_error_does_not_consume_a_writer_correction(tmp_path, monkeypatch):
    from workbench import scriptlettering

    env, eid = basis(tmp_path)
    original = scriptlettering.evidence

    def unavailable(db, episode, card):
        if card["id"] == "on":
            raise OSError("unreadable evidence")
        return original(db, episode, card)

    monkeypatch.setattr(scriptlettering, "evidence", unavailable)
    rid, calls, folder = receive(env, eid, [*pads()[9:11], prop("杯子", description="")], {})
    first = receipt(folder, 1)
    assert len(first["problems"]) == 3 and len(calls) == 1
    assert "S01、S09" in str(first["problems"]) and "杯子" in str(first["problems"])
    assert {i["owner"] for i in first["assetCheck"]["issues"]} == {"writer", "system"}
    assert not env.art(eid, "asset_design")["versions"] and not env.images.sent
    with env.db() as db:
        assert db.execute("SELECT format_attempts FROM run WHERE id=?", (rid,)).fetchone()[0] == 0


def test_lettering_does_not_hide_protected_appearance(tmp_path):
    from test_asset_card_role_text import passengers
    env, eid, card, corrected = passengers(tmp_path)
    bad = dict(corrected, imagePrompt="改成纯黑的兔子。",
               imageText=[dict(object="车票", position=face, text="X") for face in ("正面", "背面")])
    wb = env.wb
    with env.db() as db:
        errors = wb._check_draft_cards(db, eid, [bad], {"assets": [card]}, collect=True)
    assert all(part in errors[card["id"]] for part in ["正面", "背面", "灰白色毛发", "素色小围巾"])
    assert not env.images.sent


@pytest.mark.parametrize("resolved", [False, True])
def test_conflict_returns_to_the_same_expert_without_a_writer_or_paid_order(tmp_path, resolved):
    from test_asset_card_role_text import passengers
    env, eid, card, _ = passengers(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage="asset_design", progressStage="asset_design")
    conflict = dict(action="revise", reason="删除灰白色毛发", findings=[
        dict(target="event", removeText="灰白色毛发", reason="删改原句")])
    final = dict(action="approve", reason="保留原外观，其他要求已核实") if resolved else conflict
    env.codex.image_prompt_script = [lambda req: conflict, lambda req: final]
    need = wb._need(eid, card["id"])
    if resolved:
        proof = imageproof.ensure(wb, cid, need, need["image_prompt"])
        assert "灰白色毛发" in proof["full"]
    else:
        with pytest.raises(imageproof.Unapproved, match="灰白色毛发"):
            imageproof.ensure(wb, cid, need, need["image_prompt"])
    assert len(checks(env)) == 2 and not env.images.sent
    assert "必须逐字保留" in env.codex.calls[-1].prompt
    assert not any("仅修本卡未通过的生图要求" in r.prompt for r in env.codex.calls)
    proof = dict(eid=eid, raw=card["imagePrompt"], context=dict(card=card))
    legal = dict(action="revise", findings=[dict(target="event", removeText="小行李箱", reason="改道具")])
    assert not imageproof.ruling_conflicts(wb, {card["id"]: proof}, legal)
