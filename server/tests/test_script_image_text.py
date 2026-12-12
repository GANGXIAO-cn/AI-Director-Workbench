"""Visible words belong to the script, never to a free-form 07 invention."""
import json

import pytest

from helpers import Env
from test_stress_repairs import discussion
from test_unified_workflow import episode
from workbench.errors import Rejected
from workbench.executors.fake import draft


def _basis(tmp_path, *, expert=True):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    script = dict(scenes=[
        dict(id="场01", heading="店门 夜", action="阿福翻过门牌，正面写着“CLOSED!”。", dialogue="OPEN"),
        dict(id="场02", heading="清晨", action="门牌背面写着“OPEN\nAT 9”。"),
    ], supplements=[dict(subject="便签.字样", statement="便签左下角写着“CASH ONLY”。",
                         scenes=["场01"], reason="导演另给的具体字样")])
    env.save_adopt(eid, "script", script)
    env.wb.set_optional_stage(eid, "stress", True, "跳过 06，直接继承剧本")
    env.wb.open_stage(eid, "asset_design")
    if expert:
        env.wb.set_cooperation_mode(eid, "expert", "advanced")
    return env, eid


def _card(text, scene="场01"):
    return dict(id="sign", kind="prop", title="门牌", description="门牌竖直悬挂",
                sceneIds=[scene], imagePrompt="木质门牌，完整正视。",
                imageText=[dict(sceneId=scene, object="门牌", position="正面", text=text)])


def test_continuous_05_and_06_define_and_review_visible_words_without_extra_cold_read(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    status = env.wb.start_continuous(eid, target_stage="stress", command_id="through-06")
    assert status["state"] == "done", status["reason"]
    with env.db() as db:
        stages = dict(db.execute("SELECT r.id,t.stage FROM run r JOIN task t ON t.id=r.task_id"))
    calls = [r for adapter in env.wb.executors.values() for r in adapter.calls]
    writer, = [r for r in calls if stages.get(r.run_id) == "script" and r.purpose == "create"]
    cold, = [r for r in calls if r.purpose == "stress_cold_read"]
    diagnosis, = [r for r in calls if stages.get(r.run_id) == "stress" and r.purpose == "create"]
    assert "剧情文字" in writer.prompt and "英文原文" in writer.prompt and "action" in writer.prompt
    assert "剧情文字" not in cold.prompt
    assert "英文原文" in diagnosis.prompt and "不得转成制作提醒" in diagnosis.prompt
    assert "sceneIds" in diagnosis.prompt and "blocking" in diagnosis.prompt


def test_independent_05_review_and_locked_original_are_scoped(tmp_path):
    wb, _, eid = episode(tmp_path, locked=True)
    wb.set_cooperation_mode(eid, "expert", "advanced")
    action = "学徒提着蛋糕赶来。\n学徒：这是给你的。\n老人接过蛋糕，船离岸。"
    wb.executors["codex"].script = [lambda req: draft(req, scenes=json.dumps([
        dict(id="场01", heading="场01 外景 渡口 黄昏", action=action)]))]
    job = wb.create_task(eid, "script", "整理定稿")
    wb.execute_run(job["runId"])
    author, = wb.executors["codex"].calls
    assert "不得补写或翻译" in author.prompt
    art = next(a for a in wb.episode_view(eid)["artifacts"] if a["stage"] == "script")
    version, = art["versions"]
    assert version["content"]["scenes"][0]["action"] == action
    review = wb.submit_review(version["id"], "script-review")
    wb.execute_run(review["runId"])
    prompt = wb.executors["codex"].calls[-1].prompt
    assert "英文原文" in prompt and "只指出缺口" in prompt
    assert len(wb.executors["codex"].calls) == 2


def test_missing_words_repair_only_the_named_scene_and_recheck_the_original_issue(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    env.adopt_story(eid)
    missing = "阿福翻出门牌，顾客看了上面的字立即离开。"
    untouched = dict(id="场02", heading="仓库", action="阿福回到仓库整理纸箱。")
    original, _ = env.save_adopt(eid, "script", dict(scenes=[
        dict(id="场01", heading="门口", action=missing), untouched]))
    wb.set_cooperation_mode(eid, "expert", "advanced")
    wb.open_stage(eid, "stress")
    issue = dict(id="I01", stage="script", sceneIds=["场01"], evidence=missing,
                 severity="blocking", problem="门牌缺少决定顾客去留的英文原文")
    option = dict(issueId="I01", repairScope="场01", changesCore=False, proposal="明确正面的英文原文")
    reviewer = env.role_executor(eid, "review", "stress")
    reviewer.script = [lambda req: draft(req, scope="剧本", diagnosis="门牌信息缺失",
                                        issues=json.dumps([issue]), options=json.dumps([option]), productionNotes="[]")]
    diagnosis = wb.create_task(eid, "stress", "正式审查")
    env.drain(diagnosis["runId"])
    report = env.art(eid, "stress")
    version, = report["versions"]
    assert version["content"]["productionNotes"] == []
    wb.adopt(report["id"], version["id"], None, "adopt-report")
    with pytest.raises(Rejected, match="I01"):
        wb.create_task(eid, "asset_design", "按剧本传递")
    job = wb.start_repair_plan(eid, "report", "fix-sign", version["id"], {"I01": 0})
    action = "阿福翻出门牌，正面写着“CLOSED”。顾客看了立即离开。"
    env.role_executor(eid, "create", "script").script = [lambda req: draft(req, scenes=json.dumps([
        dict(id="场01", action=action), dict(id="场02", action="越界改动")]))]
    env.drain(job["runId"])
    writer = env.request(job["runId"])
    assert "英文原文" in writer.prompt and untouched["action"] not in writer.prompt
    script = env.art(eid, "script")
    assert len(script["versions"]) == 2
    repaired = script["versions"][-1]
    assert repaired["content"]["scenes"] == [dict(id="场01", heading="门口", action=action), untouched]
    verify = wb.adopt(script["id"], repaired["id"], original, "apply-sign")
    reviewer.script = [lambda req: discussion(req, [dict(id="I01", note="已写明正面字样", status="已解决")])]
    env.drain(verify["runId"])
    recheck = env.request(verify["runId"])
    assert action in recheck.prompt and "英文原文" in recheck.prompt and untouched["action"] not in recheck.prompt
    assert not wb.stress_worklist(eid)["blockers"]
    assert len([r for r in reviewer.calls if r.purpose == "stress_cold_read"]) == 1
    assert len(env.art(eid, "stress")["versions"]) == 1
    assert wb.create_task(eid, "asset_design", "按已确定的原文传递")["runId"]
    assert env.images.sent == 0


def test_card_text_requires_verbatim_source_in_the_same_scene(tmp_path):
    env, eid = _basis(tmp_path)
    from workbench.scriptlettering import card_text, evidence
    with env.db() as db:
        assert card_text(db, eid, dict(imagePrompt="空景")) == []
        sign = evidence(db, eid, dict(sceneIds=["场01"]))
        assert sign == dict(scenes=[dict(id="场01", action="阿福翻过门牌，正面写着“CLOSED!”。")], supplements=[])
        for text, scene in [("CLOSED!", "场01"), ("OPEN\nAT 9", "场02")]:
            card = _card(text, scene)
            assert card_text(db, eid, card) == card["imageText"]
        for wrong in ("CLOSED", "closed!", "CLOSE", "OPEN", "OPEN\nAT 9", "CASH ONLY", "打烊"):
            with pytest.raises(ValueError):
                card_text(db, eid, _card(wrong))
        with pytest.raises(ValueError):
            card_text(db, eid, dict(_card("CLOSED!"), sceneIds=["场02"]))
    supplement, = env.wb.production_supplements(eid)
    env.wb.decide_supplement(supplement["id"], "confirm", command_id="approve")
    with env.db() as db:
        note = _card("CASH ONLY")
        note["imageText"][0].update(object="便签", position="左下角")
        assert card_text(db, eid, note) == note["imageText"]
        assert evidence(db, eid, note)["supplements"][0]["statement"] == "便签左下角写着“CASH ONLY”。"
        assert evidence(db, eid, dict(sceneIds=["场02"]))["supplements"] == []
        with pytest.raises(ValueError):
            card_text(db, eid, _card("CASH ONLY", "场02"))


def test_legacy_quoting_never_shortens_an_inscription():
    from workbench.scriptlettering import _verbatim
    for source in ("便签写着 'CASH ONLY'。", "贴纸上写着 CASH ONLY。", "招牌显示「CASH ONLY」。"):
        assert _verbatim("CASH ONLY", source)
        assert not _verbatim("CASH", source)
        assert not _verbatim("ONLY", source)
    assert _verbatim("DON'T WAIT", "门卡上写着 “DON'T WAIT”。")
    assert _verbatim("CLOSED", "门牌正面写着 CLOSED。")
    assert not _verbatim("CLOSE", "门牌正面写着 CLOSED。")


@pytest.mark.parametrize("expert", [True, False])
def test_07_preserves_card_words_and_only_expert_checks_spelling(tmp_path, expert):
    env, eid = _basis(tmp_path, expert=expert)
    wb = env.wb
    submit = lambda word: lambda req: draft(req, strategy="lightweight", assets=json.dumps([_card(word)]))
    executor = env.role_executor(eid, "create", "asset_design")
    executor.script = [submit("CLOSEO!"), submit("CLOSED!")]
    job = wb.create_task(eid, "asset_design", "写本集素材")
    env.drain(job["runId"])
    calls = [r for r in executor.calls if r.run_id == job["runId"]]
    assert len(calls) == (2 if expert else 1)
    assert ("imageText" in calls[0].prompt) == expert
    assert "CLOSED!" in calls[0].prompt
    if expert:
        assert "英文原文" in calls[0].prompt and "不得另拟" in calls[0].prompt
        assert "CLOSEO!" in calls[1].prompt
    version, = env.art(eid, "asset_design")["versions"]
    card, = version["content"]["assets"]
    assert card["imageText"] == _card("CLOSED!" if expert else "CLOSEO!")["imageText"]
    assert card["imagePrompt"] == _card("")["imagePrompt"]
    assert len(env.art(eid, "script")["versions"]) == 1
    assert env.images.sent == 0
