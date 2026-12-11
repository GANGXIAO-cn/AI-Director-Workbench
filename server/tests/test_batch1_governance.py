"""Batch 1 governance tests: P0 role identity standard, 08/07 mixed revision, independent receipts & input breakdown."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench import mediarequests, productionnotes as pn, usageaccounting
from workbench.db import connect, dumps
from workbench.planwriting import assemble_full_plan
from workbench.storage import canonical, write_atomic


def test_p0_fixed_role_never_guesses_from_description_and_normalizes_exact_name(tmp_path):
    from helpers import Env

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    # Register minimal project role assets (milo, woman)
    assets_dir = tmp_path / "proj_assets"
    assets_dir.mkdir()
    img_milo = b"\x89PNG\r\n\x1a\nMILO_IMG"
    img_woman = b"\x89PNG\r\n\x1a\nWOMAN_IMG"
    (assets_dir / "milo.png").write_bytes(img_milo)
    (assets_dir / "woman.png").write_bytes(img_woman)
    from workbench.storage import sha256_bytes

    manifest = {
        "assets": [
            {"id": "milo", "name": "MILO", "path": "milo.png", "version": "v1", "sha256": sha256_bytes(img_milo)},
            {"id": "woman", "name": "女主人", "path": "woman.png", "version": "v1", "sha256": sha256_bytes(img_woman)},
        ]
    }
    (assets_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (assets_dir / "series.md").write_text("series", encoding="utf-8")
    (assets_dir / "voice.md").write_text("voice", encoding="utf-8")
    prod_cfg = {
        "assetRoot": str(assets_dir),
        "roleAssets": {
            "manifest": "manifest.json",
            "series": "series.md",
            "voice": "voice.md",
            "roles": ["milo", "woman"],
        },
    }
    with connect(wb.db_path) as db:
        db.execute("UPDATE project SET production=? WHERE id=?", (json.dumps(prod_cfg), pid))
        db.commit()

    # Adopt characters artifact containing legacy alias 'owner' (exact name '女主人') and new side character 'lane_opponent'
    char_doc = {
        "characters": [
            {"id": "milo", "name": "MILO"},
            {"id": "owner", "name": "女主人"},
            {"id": "lane_opponent", "name": "隔壁道对手"},
            {"id": "bowling_crowd", "name": "球馆围观顾客"},
        ]
    }
    with connect(wb.db_path) as db:
        db.execute(
            "INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES(?,?,?,?,NULL,1)",
            ("art-char", pid, eid, "characters"),
        )
        db.commit()
    v_char = wb.save_manual("art-char", None, char_doc, "char-v1")
    with connect(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (v_char["versionId"], "art-char"))
        db.commit()

    with connect(wb.db_path) as db:
        # Exact ID matches
        assert wb._resolve_fixed_role_id(db, eid, "milo") == "milo"
        assert wb._resolve_fixed_role_id(db, eid, "woman") == "woman"
        # Legacy alias with exact character name '女主人' normalizes to 'woman'
        assert wb._resolve_fixed_role_id(db, eid, "owner") == "woman"
        # Side characters mentioning '与女主人明显区分' in description MUST NOT match 'woman'
        assert wb._resolve_fixed_role_id(
            db, eid, "lane_opponent", title="隔壁道对手 身份", description="男性配角，外观体型与女主人明显区分"
        ) is None
        assert wb._resolve_fixed_role_id(
            db, eid, "bowling_crowd", title="球馆围观顾客", description="普通观众，与女主人明显区分"
        ) is None
        # Unknown roleId rejected by _asset_design_errors
        errs = wb._asset_design_errors(
            db,
            eid,
            [
                {
                    "id": "char-mystery",
                    "kind": "character",
                    "roleId": "random_unregistered_role",
                    "title": "神秘人",
                    "description": "路人",
                    "dependsOn": [],
                }
            ],
        )
        assert any("random_unregistered_role" in e for e in errs)


def test_p0_stale_identity_next_repair_cleared_without_dispatching_writer(tmp_path):
    from helpers import Env

    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    cid = "cr-e29-test"
    with connect(wb.db_path) as db:
        cursor = {
            "stage": "asset_design",
            "phase": "repair",
            "nextRepair": {
                "stage": "asset_design",
                "reason": "固定角色不匹配现行角色基准（角色：lane_opponent）",
                "method": "patch",
            },
        }
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,choice,pause_requested,created_at,updated_at,parent_id,mode,scope) "
            "VALUES(?,?,?,?,?,?,NULL,0,1,1,NULL,'full','[]')",
            (cid, eid, "delivery", "running", dumps(cursor), ""),
        )
        db.commit()

    wb._expert_repair_step(cid)
    rec = wb._continuous_record(cid)
    assert rec["cursor"].get("nextRepair") is None


def test_mixed_revision_note_merge_combines_current_batches_without_report_version():
    # 1) merge_segment_responses works even when reportVersionId is absent (writer output before ingest)
    merged = pn.merge_segment_responses(
        [
            {"id": "P03", "owner": "plan", "status": "applied", "whereIds": ["seg-06"], "reason": "第6段落实"},
            {"id": "P03", "owner": "plan", "status": "applied", "whereIds": ["seg-07"], "reason": "第7段落实"},
        ]
    )
    assert len(merged) == 1
    assert merged[0]["whereIds"] == ["seg-06", "seg-07"]
    assert "第6段落实" in merged[0]["reason"] and "第7段落实" in merged[0]["reason"]

    # 2) assemble_full_plan merges multi-segment updates in the same revision without overwriting earlier batch
    all_segments = [{"id": "seg-06"}, {"id": "seg-07"}]
    saved_by_seg = {
        "seg-06": {
            "segment": {"id": "seg-06"},
            "shots": [{"id": "S06-01", "segment": "seg-06", "action": "新第6段"}],
            "meta": {
                "productionNoteResponses": [
                    {"id": "P03", "owner": "plan", "status": "applied", "whereIds": ["seg-06"], "reason": "第6段依据"}
                ]
            },
        },
        "seg-07": {
            "segment": {"id": "seg-07"},
            "shots": [{"id": "S07-01", "segment": "seg-07", "action": "新第7段"}],
            "meta": {
                "productionNoteResponses": [
                    {"id": "P03", "owner": "plan", "status": "applied", "whereIds": ["seg-07"], "reason": "第7段依据"}
                ]
            },
        },
    }
    assembled = assemble_full_plan(all_segments, saved_by_seg)
    p03 = next(r for r in assembled["productionNoteResponses"] if r["id"] == "P03")
    assert p03["whereIds"] == ["seg-06", "seg-07"]
    assert "第6段依据" in p03["reason"] and "第7段依据" in p03["reason"]


def test_mixed_revision_plan_and_resume_skip_completed_body(tmp_path, monkeypatch):
    from helpers import Env

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    base_plan = {
        "segments": [{"id": "seg-01", "order": 1, "strategy": "flex"}, {"id": "seg-02", "order": 2, "strategy": "flex"}],
        "shots": [
            {"id": "S01-01", "segment": "seg-01", "order": 1, "duration_ms": 4000},
            {"id": "S02-01", "segment": "seg-02", "order": 2, "duration_ms": 4000},
        ],
    }
    with connect(wb.db_path) as db:
        db.execute(
            "INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES(?,?,?,?,NULL,1)",
            ("art-plan", pid, eid, "plan"),
        )
        db.commit()
    v_base = wb.save_manual("art-plan", None, base_plan, "plan-v1")
    with connect(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (v_base["versionId"], "art-plan"))
        db.commit()

    cid = "cr-mixed-test"
    calls = []

    def fake_create(cid_arg, stage_arg, instruction, **kwargs):
        calls.append(dict(stage=stage_arg, plan_segments=kwargs.get("plan_segments"), local_edit=kwargs.get("local_edit"), base=kwargs.get("base")))
        return {"versionId": f"ver-{len(calls)}"}

    wb._continuous_create = fake_create
    wb._written_candidate = lambda job: job["versionId"]
    wb._continuous_adopt = lambda *args, **kwargs: None

    registrations = []
    def register(workbench, run, stage, version, key, reason, locations):
        assert workbench is wb and run == cid
        registrations.append((stage, version, key, locations))
        return version
    monkeypatch.setattr("workbench.localrevision.route_note", register)

    # Case 1: Mixed revision (segments + reminder localEdit) executes body first, then reminder
    with connect(wb.db_path) as db:
        cursor = {
            "stage": "plan",
            "phase": "repair",
            "nextRepair": {
                "stage": "plan",
                "reason": "改第2段并更新P03",
                "method": "expert",
                "baseVersionId": v_base["versionId"],
                "segments": ["seg-02"],
                "localEdit": {"field": "productionNoteResponses", "id": "P03", "whereIds": ["seg-02"]},
            },
        }
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,choice,pause_requested,created_at,updated_at,parent_id,mode,scope) "
            "VALUES(?,?,?,?,?,?,NULL,0,1,1,NULL,'full','[]')",
            (cid, eid, "delivery", "running", dumps(cursor), ""),
        )
        db.commit()

    wb._expert_repair_step(cid)
    assert len(calls) == 1
    assert calls[0]["plan_segments"] == ["seg-02"]
    assert calls[0]["local_edit"] is None
    assert registrations == [("plan", "ver-1", "P03", ["seg-02"])]

    # Case 2: Resume when bodyCompletedVersion already recorded -> skips body, runs reminder only
    calls.clear()
    wb._continuous_cursor(
        cid,
        nextRepair={
            "stage": "plan",
            "reason": "改第2段并更新P03",
            "method": "expert",
            "baseVersionId": "ver-body-done",
            "bodyCompletedVersion": "ver-body-done",
            "segments": ["seg-02"],
            "pendingReminder": {"field": "productionNoteResponses", "id": "P03", "whereIds": ["seg-02"]},
        },
    )
    wb._expert_repair_step(cid)
    assert not calls
    assert registrations[1:] == [("plan", "ver-body-done", "P03", ["seg-02"])]


def test_independent_receipt_attempt_never_overwrites_and_preserves_submitted_block(tmp_path):
    folder = tmp_path / "finecut"
    folder.mkdir()

    # Round 1: finecut_plan gets attempt 1
    assert mediarequests.next_attempt(folder, "finecut_plan") == 1
    write_atomic(folder / "api-dispatch-1.json", canonical({"state": "completed", "purpose": "finecut_plan"}))

    # Round 1: finecut_review gets attempt 2 (does NOT overwrite 1)
    assert mediarequests.next_attempt(folder, "finecut_review") == 2
    write_atomic(folder / "api-dispatch-2.json", canonical({"state": "completed", "purpose": "finecut_review"}))

    # Round 1: finecut_decision gets attempt 3
    assert mediarequests.next_attempt(folder, "finecut_decision") == 3
    write_atomic(folder / "api-dispatch-3.json", canonical({"state": "submitted", "purpose": "finecut_decision"}))

    # Unresolved submitted finecut_decision returns 3 so duplicate submission is blocked
    assert mediarequests.next_attempt(folder, "finecut_decision") == 3


def test_usage_accounting_normalization_dedup_gaps_and_input_breakdown():
    receipts = [
        # Chat Completions receipt (cached inside prompt, reasoning inside completion)
        {
            "clientRequestId": "req-1",
            "purpose": "create",
            "state": "completed",
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 300,
                "prompt_tokens_details": {"cached_tokens": 400},
                "completion_tokens_details": {"reasoning_tokens": 200},
            },
        },
        # Duplicate poll/recovery of req-1 must NOT double count
        {
            "clientRequestId": "req-1",
            "purpose": "create",
            "eventType": "poll",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 300},
        },
        # Responses API receipt
        {
            "clientRequestId": "req-2",
            "purpose": "finecut_review",
            "state": "completed",
            "usage": {
                "input_tokens": 500,
                "output_tokens": 100,
                "input_tokens_details": {"cached_tokens": 100},
                "output_tokens_details": {"reasoning_tokens": 50},
            },
        },
        # Missing usage receipt -> recorded as explicit gap, never coerced to 0
        {
            "clientRequestId": "req-3",
            "purpose": "finecut_decision",
            "state": "completed",
        },
    ]
    summary = usageaccounting.summarize_receipts(receipts)
    totals = summary["knownTotals"]
    assert totals["requests"] == 3
    assert totals["knownRequests"] == 2
    assert totals["unknownRequests"] == 1
    assert totals["inputTokens"] == 1500
    assert totals["cachedInputTokens"] == 500
    assert totals["outputTokens"] == 400
    assert totals["reasoningTokens"] == 250
    assert totals["totalTokens"] == 1900  # cached & reasoning NOT double-added
    assert len(summary["gaps"]) == 1
    assert summary["gaps"][0]["purpose"] == "finecut_decision"

    breakdown = usageaccounting.input_material_breakdown(
        [
            {"role": "method", "name": "plan.md", "text": "a" * 300},
            {"role": "adopted_script", "name": "script", "text": "b" * 600},
            {"role": "image", "name": "ref1.png", "data": b"1234567890"},
        ]
    )
    assert breakdown["isLocalEstimate"] is True
    assert breakdown["imageAttachments"] == 1
    assert breakdown["categories"]["methods_and_rules"]["bytes"] == 300
    assert breakdown["categories"]["upstream_context"]["bytes"] == 600
    assert breakdown["categories"]["references_and_images"]["bytes"] == 10


def test_mixed_revision_preserves_untouched_segment_reminder_where_ids():
    from workbench import localrevision

    original_doc = {
        "segments": [{"id": "seg-01", "order": 1}, {"id": "seg-02", "order": 2}],
        "shots": [
            {"id": "S01-01", "segment": "seg-01", "order": 1},
            {"id": "S02-01", "segment": "seg-02", "order": 2},
        ],
        "productionNoteResponses": [
            {"id": "P03", "owner": "plan", "status": "applied", "whereIds": ["seg-01", "seg-02"], "reason": "原跨段依据"}
        ],
    }
    current_doc = {
        "segments": [{"id": "seg-01", "order": 1}, {"id": "seg-02", "order": 2}],
        "shots": [
            {"id": "S01-01", "segment": "seg-01", "order": 1},
            {"id": "S02-01", "segment": "seg-02", "order": 2},
        ],
        "productionNoteResponses": [
            {"id": "P03", "owner": "plan", "status": "applied", "whereIds": ["seg-02"], "reason": "仅改第2段"}
        ],
    }
    # Untouched seg-01 is preserved when only seg-02 is listed in reminder scope
    merged = localrevision.merge_untouched_reminder_where_ids(
        "plan",
        original_doc,
        current_doc,
        {"field": "productionNoteResponses", "id": "P03", "whereIds": ["seg-02"]},
    )
    assert merged["whereIds"] == ["seg-01", "seg-02"]

    # Explicitly marked obsoleteWhereIds are NOT resurrected
    merged_obsolete = localrevision.merge_untouched_reminder_where_ids(
        "plan",
        original_doc,
        current_doc,
        {"field": "productionNoteResponses", "id": "P03", "whereIds": ["seg-02"], "obsoleteWhereIds": ["seg-01"]},
    )
    assert merged_obsolete["whereIds"] == ["seg-02"]


def test_asset_design_multi_card_mixed_revision_and_resume(tmp_path, monkeypatch):
    from helpers import Env

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    base_design = {
        "assets": [
            {"id": "card-a", "kind": "prop", "title": "道具A", "description": "旧A", "dependsOn": []},
            {"id": "card-b", "kind": "prop", "title": "道具B", "description": "旧B", "dependsOn": []},
            {"id": "card-c", "kind": "prop", "title": "道具C", "description": "旧C", "dependsOn": []},
        ],
        "productionNoteResponses": [
            {"id": "P01", "owner": "asset_design", "status": "applied", "whereIds": ["card-c"], "reason": "卡C依据"}
        ],
    }
    with connect(wb.db_path) as db:
        db.execute(
            "INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES(?,?,?,?,NULL,1)",
            ("art-design", pid, eid, "asset_design"),
        )
        db.commit()
    v_base = wb.save_manual("art-design", None, base_design, "design-v1")
    with connect(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (v_base["versionId"], "art-design"))
        db.commit()

    cid = "cr-07-multi"
    calls = []

    def fake_create(cid_arg, stage_arg, instruction, **kwargs):
        calls.append(dict(stage=stage_arg, local_edit=kwargs.get("local_edit"), base=kwargs.get("base")))
        return {"versionId": v_base["versionId"]}

    wb._continuous_create = fake_create
    wb._written_candidate = lambda job: job["versionId"]
    wb._continuous_adopt = lambda *args, **kwargs: None

    registrations = []
    def register(workbench, run, stage, version, key, reason, locations):
        assert workbench is wb and run == cid
        registrations.append((stage, version, key, locations))
        return version
    monkeypatch.setattr("workbench.localrevision.route_note", register)

    # Multi-card 07 + reminder: runs card-a, then card-b, then reminder P01 (preserving untouched card-c)
    with connect(wb.db_path) as db:
        cursor = {
            "stage": "asset_design",
            "phase": "repair",
            "nextRepair": {
                "stage": "asset_design",
                "reason": "修卡A与卡B并更新P01",
                "method": "expert",
                "baseVersionId": v_base["versionId"],
                "assetIds": ["card-a", "card-b"],
                "localEdit": {"field": "productionNoteResponses", "id": "P01", "whereIds": ["card-a"]},
            },
        }
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,choice,pause_requested,created_at,updated_at,parent_id,mode,scope) "
            "VALUES(?,?,?,?,?,?,NULL,0,1,1,NULL,'full','[]')",
            (cid, eid, "delivery", "running", dumps(cursor), ""),
        )
        db.commit()

    wb._expert_repair_step(cid)
    assert len(calls) == 2
    assert calls[0]["local_edit"] == {"field": "assets", "id": "card-a"}
    assert calls[1]["local_edit"] == {"field": "assets", "id": "card-b"}
    expected = ("asset_design", v_base["versionId"], "P01", ["card-c", "card-a"])
    assert registrations == [expected]

    # Resume when card-a already completed: skips card-a, runs card-b then reminder P01
    calls.clear()
    wb._continuous_cursor(
        cid,
        nextRepair={
            "stage": "asset_design",
            "reason": "修卡A与卡B并更新P01",
            "method": "expert",
            "originalBaseVersionId": v_base["versionId"],
            "baseVersionId": v_base["versionId"],
            "assetIds": ["card-a", "card-b"],
            "completedAssetIds": ["card-a"],
            "pendingReminder": {"field": "productionNoteResponses", "id": "P01", "whereIds": ["card-a"]},
        },
    )
    wb._expert_repair_step(cid)
    assert len(calls) == 1
    assert calls[0]["local_edit"] == {"field": "assets", "id": "card-b"}
    assert registrations == [expected, expected]


def test_usage_accounting_merges_usage_from_recovery_without_double_counting(tmp_path):
    # Submitted record has no usage; subsequent poll/recovery brings back final usage -> merged once, 0 gaps
    receipts = [
        {"clientRequestId": "req-rec-1", "purpose": "create", "state": "submitted"},
        {
            "clientRequestId": "req-rec-1",
            "purpose": "create",
            "eventType": "recovery",
            "state": "completed",
            "usage": {"prompt_tokens": 800, "completion_tokens": 200},
        },
    ]
    summary = usageaccounting.summarize_receipts(receipts)
    assert summary["knownTotals"]["requests"] == 1
    assert summary["knownTotals"]["knownRequests"] == 1
    assert summary["knownTotals"]["unknownRequests"] == 0
    assert summary["knownTotals"]["totalTokens"] == 1000
    assert summary["gaps"] == []

    # Per-dispatch breakdown writes explicit local estimate file for batch/format-repair calls
    out = usageaccounting.record_dispatch_breakdown(
        tmp_path,
        "seg-01-a2",
        [{"role": "method", "name": "plan.md", "text": "x" * 150}],
        prompt="p" * 300,
        images=[tmp_path / "img.png"],
        is_format_repair=True,
    )
    assert out["isLocalEstimate"] is True
    assert out["isFormatRepair"] is True
    assert out["actualPromptBytes"] == 300
    assert out["actualImageCount"] == 1
    assert (tmp_path / "input-breakdown-seg-01-a2.json").is_file()
