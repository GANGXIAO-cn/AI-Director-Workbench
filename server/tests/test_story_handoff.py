"""Opening continuity is part of the existing writing and review requests."""
import pytest

from helpers import Env
from test_unified_workflow import episode, save_adopt
from workbench import prompts


@pytest.mark.parametrize("stage", ["treatment", "script"])
def test_adopted_opening_is_in_the_actual_writing_request(tmp_path, stage):
    wb, _, eid = episode(tmp_path, config="puggy")
    save_adopt(wb, eid, "story", {"synopsis": "猫已经举起红拍拦车，车立刻停下。"})
    save_adopt(wb, eid, "characters", {"characters": [
        dict(id="cat", name="小猫", identity="猫", goal="拦车", behavior="举拍")]})
    wb.set_optional_stage(eid, "world", True, "日常世界")
    if stage == "script":
        save_adopt(wb, eid, "treatment", dict(scenes=[
            dict(id="S01", heading="路边", event="小车单独驶来，猫随后拦车", result="刹车")],
            durationBudget="10 秒"))
    task = wb.create_task(eid, stage, "沿用故事写本稿")
    wb.execute_run(task["runId"])
    calls = [r for r in wb.executors["codex"].calls if r.run_id == task["runId"]]
    assert len(calls) == 1
    prompt = calls[0].prompt
    assert "猫已经举起红拍拦车" in prompt and "导演明确指定的内容优先" in prompt
    assert "首场起始状态" in prompt and "旧选题里的备选写法不能覆盖" in prompt
    if stage == "script":
        assert "小车单独驶来" in prompt


def test_story_review_and_expert_get_same_threshold(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode(config="puggy")
    wb = env.wb
    env.adopt_story(eid)
    reviews = [req for ex in wb.executors.values() for req in ex.calls if req.purpose == "review"]
    assert len(reviews) == 1
    entry, = prompts.story_guidance("puggy", "adapt", "story", "review")
    assert entry["text"] in reviews[0].prompt
    job = wb.create_task(eid, "story", "本次只验收点名动作", discussion_only=True,
                         creation_role="expert", workspace_revision=env.art(eid, "story")["revision"],
                         bounded_judgment=dict(kind="返修验收", materials={}))
    manifest = wb.run_manifest(job["runId"])["manifest"]
    assert entry["text"] in [e["text"] for e in wb.store.manifest_texts(manifest)]


def test_diagnosis_threshold_does_not_reach_the_cold_reader(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode(config="puggy")
    env.adopt_story(eid)
    env.save_adopt(eid, "script", dict(scenes=[dict(id="场01", heading="路边", action="举拍拦车。")]))
    job = env.wb.create_task(eid, "stress", "独立冷读和诊断")
    env.drain(job["runId"])
    cold, = [req for ex in env.wb.executors.values() for req in ex.calls if req.purpose == "stress_cold_read"]
    assert "只有整项动作缺失" not in cold.prompt
    assert "只有整项动作缺失" in env.request(job["runId"]).prompt


def test_scope_exclusions_and_skipped_diagnosis():
    for profile, intent in (("marketing_tiktok", "adapt"), ("_template", "adapt"), ("puggy", "locked_screenplay")):
        for stage in ("story", "treatment", "script", "stress"):
            for purpose in ("review", "create"):
                assert not prompts.story_guidance(profile, intent, stage, purpose)
    assert not prompts.story_guidance("puggy", "adapt", "script", "revise")
    assert not prompts.story_guidance("puggy", "adapt", "stress", "revise", discussion=True)
    assert not prompts.story_guidance("puggy", "adapt", "script", "revise", judgment="选图")
    review, = prompts.story_guidance("puggy", "adapt", "script", "review")
    assert "实际前三秒留到粗剪核对" in review["text"]
    assert "只有整项动作缺失" in review["text"]
