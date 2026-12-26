"""08 reports all checkable issues within each original shooting unit."""
import copy
import json

import pytest

from test_planwriting import make_shooting_episode
from workbench import planwriting
from workbench.executors.fake import sections


def spec(sid, order=1):
    return dict(id=sid, order=order, sceneId=f"S{order:02}", duration_ms=6000, action="进门")


def shot(sid, n, ms):
    return dict(id=f"{sid}_S{n:02}", segment=sid, order=n, duration_ms=ms, camera="全景",
                action=f"动作{n}", visibleRoles=["milo"], propStates={}, continuity="承接")


def shots(sid, durations=(2000, 2000, 2000)):
    return [shot(sid, n, ms) for n, ms in enumerate(durations, 1)]


def cue(**kwargs):
    return dict(dict(speaker="MILO", text="Go!", mode="reading", read_ms=1000), **kwargs)


def test_both_bad_times_and_independent_patch_fields_are_reported():
    base = shots("A")
    before = copy.deepcopy(base)
    scope = {s["id"]: ["duration_ms"] for s in base}
    scope["A_S02"].extend(["camera", "action"])
    updates = [dict(id=s["id"], duration_ms=ms) for s, ms in zip(base, (3000, 1500, 1500))]
    updates[1].update(camera="", action=False)
    with pytest.raises(ValueError) as caught:
        planwriting.patch_shot_fields(base, updates, scope, required=scope)
    message = str(caught.value)
    for key in ("A_S02 的 duration_ms", "A_S03 的 duration_ms", "A_S02 的 camera", "A_S02 的 action"):
        assert key in message
    assert "未收到必改" not in message and "合计 6000" not in message and base == before
    updates[1].update(duration_ms=1000, action="拉开门", camera="近景")
    updates[2].update(duration_ms=2000)
    updated = planwriting.patch_shot_fields(base, updates[::-1], scope, required=scope)
    assert [s["duration_ms"] for s in updated] == [3000, 1000, 2000]
    assert updated[2] == base[2] and base == before


def test_patch_duplicate_invalid_and_missing_have_separate_locations():
    current = shots("A")
    scope = {s["id"]: ["action"] for s in current}
    with pytest.raises(ValueError) as caught:
        planwriting.patch_shot_fields(current, [dict(id="A_S01", action="前景"), dict(id="A_S01", action="后景"),
                                                  dict(id="A_S02", action="")], scope)
    message = str(caught.value)
    assert all(s in message for s in ("重复", "A_S01", "A_S02", "格式无效", "A_S03", "未收到"))


def test_only_measurable_segments_are_totalled_and_cues_are_checked():
    first = shots("A", (1500, 1500, 3000))
    first[0].update(action="", camera="", visibleRoles="无", propStates=[])
    first[1].update(dialogueCues=[cue(throughShotIndex=99)])
    second = shots("B", [3000] * 6)
    fields = dict(segments=[dict(id="A"), dict(id="B")], shots=first + second)
    original = copy.deepcopy(fields)
    with pytest.raises(ValueError) as caught:
        planwriting.normalize_and_validate_batch(fields, [spec("A"), spec("B", 2)], {"milo"})
    message = str(caught.value)
    for key in ("A_S01", "A_S02", "action", "camera", "visibleRoles", "propStates", "无对白角色",
                "throughShot", "合计待核", "B", "18000", "15 秒"):
        assert key in message
    assert message.count("观看窗口须为") == 2 and "A 段内窗口合计 6000" not in message
    assert fields == original


def test_grid_cells_report_bad_reference_and_missing_picture_in_one_pass():
    cells = [dict(shotIndex=1, visual=f"画面{n}") for n in range(9)]
    cells[1].update(shotIndex=12, visual="")
    cells[7].update(shotIndex=13)
    fields = dict(segments=[dict(id="A", strategy="grid", cells=cells)], shots=shots("A"))
    with pytest.raises(ValueError) as caught:
        planwriting.normalize_and_validate_batch(fields, [spec("A")], set())
    message = str(caught.value)
    assert all(key in message for key in ("gridPrompt", "第 2 格", "第 8 格", "缺少 visual", "12", "13"))


def test_only_bad_segment_corrected_once_other_scene_and_numbers_remain_intact(tmp_path):
    specs = [spec("A"), spec("B", 2)]
    env, _, eid = make_shooting_episode(tmp_path, specs, silent_roles=["milo"], strict_schema=False)
    wb = env.wb

    def reply(sid, bad=False):
        def generate(req):
            rows = shots(sid, (3000, 1500, 1500) if bad else (3000, 1000, 2000))
            if bad:
                rows[0]["dialogueCues"] = [cue()]
            return dict(segments=[dict(id=sid, strategy="flex", purpose="进入房间")], shots=rows)
        return generate

    env.codex.script = [reply("A"), reply("B", True), reply("B")]
    job = wb.create_task(eid, "plan", "分段起草")
    env.drain(job["runId"])
    calls = [r for r in env.codex.calls if r.run_id == job["runId"] and "plan_batch" in sections(r.prompt)]
    assert [json.loads(sections(r.prompt)["plan_batch"])["segmentIds"] for r in calls] == [["A"], ["B"], ["B"]]
    assert [r.attempt for r in calls] == [1, 1, 2]
    assert all(key in calls[-1].prompt for key in ("B_S02 观看窗口", "B_S03 观看窗口", "无对白角色", "合计待核"))
    record, = wb.store.run_dir(job["runId"]).glob("plan-batch-*/validation-attempt-*.json")
    receipt = json.loads(record.read_bytes())
    assert receipt["segment"] == "B" and receipt["attempt"] == 1
    assert [(i["shot"], i["field"], i["status"]) for i in receipt["issues"]] == [
        ("B_S02", "duration_ms", "error"), ("B_S03", "duration_ms", "error"),
        ("B_S01", "dialogueCues", "error"), (None, "duration_ms", "pending")]
    assert all(i["segment"] == "B" and i["message"] in calls[-1].prompt for i in receipt["issues"])
    version, = env.art(eid, "plan")["versions"]
    assert [s["duration_ms"] for s in version["content"]["shots"]] == [3000, 1000, 2000] * 2
    assert [s["origin"]["scene"] for s in version["content"]["shots"]] == ["S01"] * 3 + ["S02"] * 3
    assert wb.adoption_gate(version["id"])["formatErrors"] == [] and not env.images.sent


def test_ruling_reports_unwritable_fields_and_independent_duration_conflicts():
    plan = dict(segments=[dict(id="A", duration_ms=6000), dict(id="B", duration_ms=6000)],
                shots=shots("A") + shots("B"))
    order = dict(segments=["A", "B"], shotFields={"A_S01": ["order"], "A_S02": ["origin"],
                                                "B_S02": ["duration_ms"]}, segmentFields={"A": ["sceneId"]})
    message = "；".join(planwriting.ruling_scope_errors(plan, order))
    assert all(key in message for key in ("A_S01", "A_S02", "order", "origin", "sceneId", "B_S02", "6000"))
    assert not planwriting.ruling_scope_errors(plan, dict(segments=["A"], shotFields={"A_S01": ["action"]}))


def test_manual_draft_checks_other_segments_and_silent_roles_without_dispatch(tmp_path):
    env, _, eid = make_shooting_episode(tmp_path, [spec("A"), spec("B", 2)], silent_roles=["milo"])
    board = env.plan86({"A": [3000, 3000], "B": [3000] * 6})
    board["shots"][0]["dialogueCues"] = [cue(throughShot="S03")]
    art = env.art(eid, "plan")
    vid = env.wb.save_manual(art["id"], None, board, "08-save")["versionId"]
    gate = env.wb.adoption_gate(vid)
    assert not gate["adoptable"]
    assert all(key in "、".join(gate["formatErrors"]) for key in ("结束镜", "无对白角色", "B 时长超过本集"))
    assert env.wb.adoption_gate(vid)["formatErrors"] == gate["formatErrors"]
    assert env.art(eid, "plan")["adopted_version_id"] == art["adopted_version_id"]
    assert not env.codex.calls and not env.images.sent
