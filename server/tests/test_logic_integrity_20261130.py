"""Verification tests for the 2026-11-30 logic integrity audit (I01-I11)."""
import json
from pathlib import Path

import pytest

from helpers import Env
from workbench import (
    boardsegments,
    contracts,
    deliveryrepair,
    manuscriptscope,
    planreview,
    planscenes,
    replyformat,
    stages,
    stressrepairs,
    stressrouting,
)
from workbench.errors import Rejected, ReportLimitReached


def _dummy_run():
    return dict(
        id="run-1",
        input_hash="a" * 64,
        base_version_id=None,
    )


def _dummy_task(stage="script"):
    return dict(artifact_id="art-1", stage=stage)


# --- I01: 06 stage field meaning vs fixed script repair target ---

@pytest.mark.parametrize("raw_stage", ["06", "06故事审查", "06 故事审查", "stress", "故事审查", "剧本审查"])
def test_i01_issue_stage_recognizes_stress_labels(raw_stage):
    assert stressrepairs.issue_stage(raw_stage) == "stress"


def test_i01_start_repair_plan_accepts_stress_source_stage_and_targets_script(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, episode = env.new_episode(code="E39")
    # Adopt minimal 05 script + 06 stress report whose issue.stage is "06 故事审查"
    from workbench.db import transaction
    script_doc = {
        "scenes": [{"id": "SC01", "heading": "客厅", "action": "MILO 走进客厅。"}],
        "shootingSegments": [{"id": "SC01-S01", "sceneId": "SC01", "durationSec": 6}],
        "notes": "",
    }
    report_doc = {
        "retelling": "MILO 走进客厅。",
        "scope": "全剧本 1 场",
        "diagnosis": "开头动作偏弱",
        "issues": [
            {
                "id": "I01",
                "stage": "06 故事审查",
                "sceneIds": ["SC01"],
                "evidence": "MILO 走进客厅。",
                "problem": "缺少嗅味和视线跟随",
                "severity": "blocking",
            }
        ],
        "options": [
            {
                "issueId": "I01",
                "repairScope": "SC01",
                "proposal": "在 SC01 增加嗅味、舔嘴和视线跟随",
                "changesCore": False,
            }
        ],
        "productionNotes": [],
        "notes": "",
    }
    with transaction(wb.db_path) as db:
        ep = wb._episode_in(db, episode)
        script_aid = wb._ensure_artifact(db, ep, "script")
        script_vid = wb._new_version(db, script_aid, None, "manual", script_doc, None, "init script")
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (script_vid, script_aid))
        stress_aid = wb._ensure_artifact(db, ep, "stress")
        stress_vid = wb._new_version(db, stress_aid, None, "ai", report_doc, None, "init stress")
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (stress_vid, stress_aid))

    plan = wb.start_repair_plan(
        episode,
        "report",
        "cmd-i01-e39",
        report_version_id=stress_vid,
        choices={"I01": 0},
    )
    assert plan["planId"]
    work = wb.stress_worklist(episode)
    created = next(p for p in work["plans"] if p["id"] == plan["planId"])
    assert [s["stage"] for s in created["steps"]] == ["script", "stress"]
    assert [s["action"] for s in created["steps"]] == ["revise", "verify"]
    assert created["issues"][0]["stage"] == "script"
    assert created["issues"][0]["sourceStage"] == "stress"


# --- I02 & I08: Empty notes accepted at envelope layer; concise field-path errors ---

@pytest.mark.parametrize(
    "stage",
    ["story", "characters", "world", "treatment", "script", "stress", "asset_design", "acting", "plan", "prompts"],
)
def test_i02_empty_notes_allowed_by_contract_envelope(stage):
    internal = replyformat.document_to_internal(
        _dummy_run(),
        _dummy_task(stage),
        {"fields": {"notes": ""}},
        writable=stages.WRITABLE[stage],
    )
    assert contracts.validate(internal) == []


def test_i02_required_body_empty_still_rejected_by_content_rules():
    assert stages.check_content("story", {"synopsis": "", "notes": ""})
    assert stages.check_content("script", {"scenes": [{"id": "SC01", "action": ""}], "notes": ""})
    assert stages.check_content("publish", {"title": "", "body": "正文", "tags": []})
    assert stages.check_content("script", {"scenes": [{"id": "SC01", "action": "有效动作"}], "notes": ""}) == []


def test_i08_contract_error_points_to_exact_field_without_dumping_manuscript():
    huge_scenes = [{"id": f"SC{i:02d}", "action": "A" * 500} for i in range(1, 15)]
    bad_result = {
        "schemaVersion": 1,
        "runId": "run-1",
        "inputFingerprint": "a" * 64,
        "kind": "draft",
        "baseVersionId": None,
        "changes": [
            {"targetId": "art-1", "field": "scenes", "value": json.dumps(huge_scenes, ensure_ascii=False)},
            {"targetId": "art-1", "field": "notes", "value": 12345},
        ],
    }
    errors = contracts.validate(bad_result)
    assert errors
    assert "changes[1](notes).value" in errors[0]
    assert len(errors[0]) < 300


# --- I03 & I04: Unselected empty keys normalized; stress.options isolated by issueId ---

def test_i03_unselected_empty_row_fields_ignored_during_scope_validation():
    report = {
        "retelling": "复述",
        "scope": "全剧本",
        "diagnosis": "诊断",
        "issues": [
            {"id": "I01", "stage": "06 故事审查", "problem": "问题1", "severity": "blocking"},
            {"id": "I02", "stage": "05 剧本", "problem": "问题2", "severity": "normal"},
        ],
        "options": [
            {"issueId": "I01", "proposal": "方案1A", "changesCore": False},
            {"issueId": "I01", "proposal": "方案1B", "changesCore": False},
            {"issueId": "I02", "proposal": "方案2A", "changesCore": False},
        ],
        "productionNotes": [{"id": "P06", "sceneIds": ["SC01"], "note": "保持灯光"}],
        "notes": "",
    }
    fields = manuscriptscope.catalog("stress", report)
    raw_scope = {"issues": ["I01"], "productionNotes": []}
    assert manuscriptscope.validate(raw_scope, fields) == []
    normalized = manuscriptscope.normalize_scope(raw_scope, fields)
    assert normalized == {"issues": ["I01"]}


def test_i04_stress_options_scoped_by_issue_id_preserves_other_issues():
    report = {
        "retelling": "复述",
        "scope": "全剧本",
        "diagnosis": "诊断",
        "issues": [
            {"id": "I01", "problem": "问题1", "severity": "blocking"},
            {"id": "I02", "problem": "问题2", "severity": "normal"},
        ],
        "options": [
            {"issueId": "I01", "proposal": "旧1A", "changesCore": False},
            {"issueId": "I01", "proposal": "旧1B", "changesCore": False},
            {"issueId": "I02", "proposal": "旧2A", "changesCore": False},
        ],
        "productionNotes": [],
        "notes": "",
    }
    fields = manuscriptscope.catalog("stress", report)
    assert isinstance(fields["options"], dict)
    assert set(fields["options"]) == {"I01", "I02"}
    # Whole-field null alone for options must be rejected; alongside issues it is stripped so options cannot be overwritten
    assert manuscriptscope.validate({"options": None}, fields)
    assert manuscriptscope.normalize_scope({"issues": ["I01"], "options": None}, fields) == {"issues": ["I01"]}

    # Updating only I01 options keeps I02 untouched even if model tries to sneak I02 in
    merged = manuscriptscope.merge(
        "stress",
        report,
        {"options": ["I01"]},
        {
            "options": [
                {"issueId": "I01", "proposal": "新1A", "changesCore": False},
                {"issueId": "I01", "proposal": "新1B", "changesCore": False},
                {"issueId": "I02", "proposal": "篡改2A", "changesCore": True},
            ]
        },
    )
    i01_props = [o["proposal"] for o in merged["options"] if o["issueId"] == "I01"]
    i02_props = [o["proposal"] for o in merged["options"] if o["issueId"] == "I02"]
    assert i01_props == ["新1A", "新1B"]
    assert i02_props == ["旧2A"]


# --- I05 & I06: System Rejected flag & ReportLimitReached exception ---

def test_i05_and_i06_exception_types():
    err = Rejected("内部状态错", system=True)
    assert err.system is True
    limit_err = ReportLimitReached("整份故事审查已到本轮上限，请接续专家裁决")
    assert isinstance(limit_err, Exception)


# --- I07: Format recovery stops auto-spinning after LIMIT ---

def test_i07_format_block_respects_wake_limit(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, episode = env.new_episode(code="E40")
    from workbench.db import transaction, dumps
    with transaction(wb.db_path) as db:
        cid = "cont-i07"
        block = wb._recovery_block("run:script:create:format", "transient", provider="codex", role="create")
        block["cause"] = "format_retry"
        block["at"] = 100.0
        block["lastTry"] = 100.0
        cursor = {
            "stage": "script",
            "blocks": [block],
            "wakeCounts": {block["id"]: 3},  # Already hit LIMIT['transient'] == 3
            "formatRound": 3,
            "ownedRuns": [],
            "queue": [],
            "base": {},
        }
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,mode,state,pause_requested,reason,cursor,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cid, episode, "delivery", "full", "waiting_external", 0, "格式校验未通过", dumps(cursor), 100.0, 100.0),
        )
    ready = wb.changed_continuous_runs(now=500.0)
    assert cid not in ready
    rec = wb._continuous_record(cid)
    assert rec["state"] == "failed"
    assert "格式补正多次出现相同校验错误" in (rec["reason"] or "")


# --- I09 & I10: 08 scene review notes isolation & authoritative scene alignment ---

def test_i09_and_i10_scene_review_filters_notes_and_aligns_authoritative_scene():
    script = {
        "scenes": [
            {"id": "SC01", "heading": "场景1", "action": "动作1"},
            {"id": "SC02", "heading": "场景2", "action": "动作2"},
        ],
        "shootingSegments": [
            {"id": "G01", "sceneId": "SC01"},
            {"id": "G02", "sceneId": "SC02"},
        ],
    }
    plan = {
        "notes": "SC01：注意自然光。\nSC02：特写红球滚进床底。\n整集通用备注不要带他场秘密。",
        "segments": [
            {"id": "G01", "order": 1, "strategy": "flex"},
            {"id": "G02", "order": 2, "strategy": "flex"},
        ],
        "shots": [
            # Stale origin.scene says SC02 even though adopted script says G01 belongs to SC01
            {"id": "S01", "segment": "G01", "order": 1, "origin": {"scene": "SC02"}, "action": "开场"},
            {"id": "S02", "segment": "G02", "order": 2, "origin": {"scene": "SC02"}, "action": "第二场"},
        ],
    }
    resolved = planscenes.resolve_plan_scenes(plan, script)
    sc01 = resolved["byScene"]["SC01"]
    assert sc01["shots"][0]["origin"]["scene"] == "SC01"
    assert resolved["normalizedShotScenes"]["S01"] == {"from": "SC02", "to": "SC01"}

    entries = [
        {"role": "reviewed_version", "name": "plan.json", "text": json.dumps(plan, ensure_ascii=False)},
        {"role": "adopted_script", "name": "script.json", "text": json.dumps(script, ensure_ascii=False)},
    ]
    scoped = planreview._scoped_review_entries(entries, plan, resolved["sceneOrder"], sc01, 1, 2, script)
    plan_text = next(e["text"] for e in scoped if e["role"] == "reviewed_version")
    assert "红球滚进床底" not in plan_text
    assert "SC02" not in plan_text
    assert "SC01：注意自然光。" in plan_text

    # boardsegments.scene_slice also aligns shot origin.scene and filters notes
    packet = boardsegments.scene_slice(
        {
            "shots": plan["shots"],
            "segments": plan["segments"],
            "scriptScenes": script["scenes"],
            "shootingSegments": script["shootingSegments"],
            "notes": [{"id": "P01", "sceneIds": ["SC01"], "note": "仅SC01"}, {"id": "P02", "sceneIds": ["SC02"], "note": "仅SC02"}],
            "decisions": [],
            "settings": {},
            "stageRequirements": "",
            "observations": [],
        },
        "SC01",
        ["G01"],
        ["SC01", "SC02"],
    )
    assert [n["id"] for n in packet["notes"]] == ["P01"]
    assert packet["shots"][0]["origin"]["scene"] == "SC01"


# --- I11: 11 delivery non-timing patch guards against rewriting plot/dialogue ---

def test_i11_non_timing_delivery_repair_blocks_plot_rewrite_and_allows_scoped_fix():
    orig = "00:00-00:03 图片1 MILO 稳稳递球给 LEO，微笑说：接住！\n00:03-00:06 图片2 LEO 接住球转身跑开。"
    shots = [{"id": "S01", "dialogue": "接住！"}]

    # Rewriting plot action must be blocked
    rewritten = "00:00-00:03 图片1 MILO 把球扔进垃圾桶，冷漠转身离开。\n00:03-00:06 图片2 LEO 接住球转身跑开。"
    assert deliveryrepair.non_timing_edit_errors(orig, rewritten, "修复本段结构", shots)

    # Changing timing window in non-timing repair must be blocked
    bad_time = "00:00-00:04 图片1 MILO 稳稳递球给 LEO，微笑说：接住！\n00:04-00:06 图片2 LEO 接住球转身跑开。"
    assert deliveryrepair.non_timing_edit_errors(orig, bad_time, "修复本段结构", shots)

    # Reference-label fix preserving body text passes
    label_fix = deliveryrepair.apply_scoped_replacements(orig, [{"before": "图片2", "after": "图片1"}])
    assert deliveryrepair.non_timing_edit_errors(orig, label_fix, "正文引用了不存在的参考 图片2", shots) == []


def test_settle_stress_plan_clears_duplicate_legacy_unsettled_attempts(tmp_path):
    from workbench.db import transaction, dumps
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode(code="E39")
    cid = "cont-e39-legacy"
    method = "在场1增加嗅味和舔嘴动作"
    cursor = {
        "stage": "stress",
        "phase": "repair",
        "rounds": {"I01": 1},
        "attempts": {
            "I01": [
                {"decisionId": "d1", "method": method, "planId": None, "result": "待复核", "round": 1, "settled": False},
                {"decisionId": "d2", "method": method, "planId": "plan-1", "result": "done", "round": 1, "settled": True},
            ]
        },
        "ownedRuns": [],
        "queue": [],
        "base": {},
    }
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,mode,state,pause_requested,reason,cursor,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cid, eid, "delivery", "full", "running", 0, None, dumps(cursor), 100.0, 100.0),
        )
    plan = {"id": "plan-1", "state": "done", "issues": [{"id": "I01", "option": {"proposal": method}}]}
    wb._settle_stress_plan(cid, plan, "done")
    updated = wb._continuous_record(cid)["cursor"]["attempts"]["I01"]
    assert all(item["settled"] is True and item["result"] == "done" for item in updated)


def test_shooting_segments_normalizes_camel_case_duration_ms():
    from workbench import planwriting, shooting
    script = {
        "shootingSegments": [
            {"id": "seg-01", "sceneId": "1", "order": 1, "durationMs": 12000},
            {"id": "seg-02", "sceneId": "2", "order": 2, "durationSec": 6},
        ]
    }
    segs = planwriting.shooting_segments(script)
    assert [s["duration_ms"] for s in segs] == [12000, 6000]
    assert shooting.writing_problems("script", script) == []
