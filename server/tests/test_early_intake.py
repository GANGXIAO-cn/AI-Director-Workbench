"""Use the existing manuscript gates, including optional fields and system-owned IDs."""
import copy
import json

import pytest

from helpers import Env
from test_stress_report_routing import prepare
from workbench import shooting, stages, storycheck, workflow
from workbench.executors.fake import draft


def test_cast_rows_keep_line_numbers_and_one_copy_of_the_table_instructions():
    header = "| 角色ID | 身份与作用 | 独立身份基准 |\n|---|---|---|\n"
    table = header + "| cat | 主角 | 需要 |\n| cat | 伙伴 | 是 |\n| fox | 待填 | 不需要 |\n| bear | 配角 |\n"
    problems = storycheck.check_story(dict(synopsis="TODO", cast=table, notes="", handoff=""))
    msg = "、".join(problems)
    assert all(word in msg for word in ("故事梗概", "第 4 行", "重复", "独立身份基准须写", "第 5 行", "第 6 行", "列数"))
    assert msg.count(storycheck.CAST_FORMAT) == 1 and "交接说明" not in msg
    assert not storycheck.check_story(dict(synopsis="两人完成交接。", cast="", handoff=""))
    assert list(storycheck.cast_records(header + "| cat | 主角 | 需要 |\n| fox | 伙伴 | 不需要 |")) == ["cat", "fox"]


@pytest.mark.parametrize("stage,field,row,fields", [
    ("characters", "characters", dict(id="A", name="甲", identity="邻居", goal="开门", behavior="敲门"), ("goal", "identity")),
    ("world", "rules", dict(id="A", rule="只进不出", choiceImpact="不能折返"), ("rule", "choiceImpact")),
    ("treatment", "scenes", dict(id="A", heading="白天", event="开门", result="进屋"), ("event", "result")),
])
def test_existing_row_checks_cover_every_readable_item(stage, field, row, fields):
    submitted = [dict(row, **{fields[0]: ""}), dict(row, **{fields[1]: ""}), dict(row, id="B")]
    before = copy.deepcopy(submitted)
    messages = "、".join(workflow.check(stage, {field: submitted, "notes": ""}))
    assert all(key in messages for key in ("第 1 项", "第 2 项", "唯一", *fields))
    assert "第 3 项" not in messages and before == submitted
    assert not workflow.check(stage, {field: [row], "notes": ""})


def test_bad_scene_and_segment_ids_do_not_hide_other_actions_and_times():
    doc = dict(scenes=[dict(id="A", action=""), dict(id="A", action="回屋"), dict(id="C", action=" ")],
               shootingSegments=[dict(id="X", duration_ms=500), None, dict(id="X", duration_ms=16000),
                                 dict(id="Y", duration_ms=6000)])
    before = copy.deepcopy(doc)
    errors = stages.check_content("script", doc)
    assert all(s in "、".join(errors) for s in ("第 1 场", "第 2 场", "唯一场号", "第 3 场"))
    budgets = "、".join(shooting.writing_problems("script", doc))
    assert budgets.count("拍摄预算") == 2 and "唯一段号" in budgets and "第 2" in budgets
    assert doc == before and "Y" not in budgets
    assert not shooting.writing_problems("script", {"scenes": [doc["scenes"][1]]})


def test_script_correction_includes_independent_shooting_budgets_without_changing_manual_gate(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    writer = env.role_executor(eid, "create", "script")

    def script_reply(req):
        bad = req.attempt == 1
        return draft(req, scenes=json.dumps([dict(id="A", action="" if bad else "开门"), dict(id="B", action="回屋")]),
                     shootingSegments=json.dumps([dict(id="X", sceneId="A", duration_ms=2000 if bad else 6000),
                                                  dict(id="Y", sceneId="B", duration_ms=20000 if bad else 8000)]))

    writer.script = [script_reply, script_reply]
    rid = env.wb.create_task(eid, "script", "按原场写剧本")["runId"]
    env.drain(rid)
    calls = [c for c in writer.calls if c.run_id == rid]
    assert [c.attempt for c in calls] == [1, 2]
    assert len(env.art(eid, "script")["versions"]) == 1 and not env.images.sent
    assert all(key in calls[-1].prompt for key in ("第 1 场", "X 拍摄预算", "Y 拍摄预算"))
    assert not stages.check_content("script", dict(scenes=[dict(id="A", action="开门")],
                                                   shootingSegments=[dict(id="X", duration_ms=2000)]))


def test_report_lists_grades_options_and_notes_together_without_a_second_cold_read(tmp_path):
    env, eid, _ = prepare(tmp_path)
    reviewer = env.role_executor(eid, "review", "stress")

    def report(req):
        bad = req.attempt == 1
        issues = [dict(id=f"I{n}", stage="05", evidence="检查门锁", problem="动作", severity="?" if bad else "normal")
                  for n in (1, 2)]
        options = [dict(issueId=i["id"], repairScope="场01", proposal="交接", changesCore=None if bad else False)
                   for i in issues]
        notes = [dict(id="P1", note="" if bad else "保留动作", sceneIds=["场01"])]
        return draft(req, scope="剧本", diagnosis="检查动作", issues=json.dumps(issues),
                     options=json.dumps(options), productionNotes=json.dumps(notes))

    reviewer.script = [report, report]
    rid = env.wb.create_task(eid, "stress", "审查剧本", creation_role="review")["runId"]
    env.drain(rid)
    sent = [r for r in reviewer.calls if r.run_id in (rid, rid + ":cold-read")]
    assert sum(r.purpose == "stress_cold_read" for r in sent) == 1
    drafts = [r for r in sent if r.purpose != "stress_cold_read"]
    assert [r.attempt for r in drafts] == [1, 2]
    assert len(env.art(eid, "stress")["versions"]) == 1 and not env.images.sent
    assert all(key in drafts[-1].prompt for key in ("issues 第 1 项", "issues 第 2 项", "severity",
                                                     "options 第 1 项", "options 第 2 项", "productionNotes 第 1 项"))
