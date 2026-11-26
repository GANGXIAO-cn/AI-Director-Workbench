"""Batch 2 governance tests: Topic 5 uploaded product baseline (real attachments + impact), shortcodes, redundant params."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench import contracts, imageassess, replyformat, shortcodes
from workbench.continuous_images import image_choice_decisions, validate_image_choices
from workbench.db import connect


def test_topic5_uploaded_product_baseline_real_attachments_and_affected_impacts(tmp_path):
    from helpers import Env
    from io import BytesIO
    from PIL import Image

    def png_bytes(rgb):
        buf = BytesIO()
        Image.new("RGB", (8, 8), rgb).save(buf, format="PNG")
        return buf.getvalue()

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()

    # Upload 3 original product reference angles (like E30)
    up1 = wb.register_asset(pid, "perch_front.png", png_bytes((255, 0, 0)), "reference", episode_id=eid)
    up2 = wb.register_asset(pid, "perch_side.png", png_bytes((0, 255, 0)), "reference", episode_id=eid)
    up3 = wb.register_asset(pid, "perch_fold.png", png_bytes((0, 0, 255)), "reference", episode_id=eid)
    wrong_gen = wb.register_asset(pid, "wrong_perch.png", png_bytes((120, 120, 0)), "prop", episode_id=eid)
    derived_scene = wb.register_asset(pid, "scene_with_wrong_perch.png", png_bytes((0, 120, 120)), "scene", episode_id=eid)

    # Create adopted asset_design with product need + dependent scene need
    design_doc = {
        "assets": [
            {"id": "prop-window-perch", "kind": "prop", "title": "窗台吊床商品基准", "description": "折叠猫吊床", "imagePrompt": "cat window perch", "dependsOn": []},
            {"id": "scene-living-perch", "kind": "scene", "title": "含吊床的客厅窗边", "description": "窗边装有吊床", "imagePrompt": "living room window with perch", "dependsOn": ["prop-window-perch"]},
        ]
    }
    plan_doc = {
        "segments": [{"id": "seg-01", "order": 1, "strategy": "flex"}],
        "shots": [{"id": "S01-01", "segment": "seg-01", "order": 1, "duration_ms": 4000, "startAssetId": wrong_gen["versionId"]}],
    }
    with connect(wb.db_path) as db:
        db.execute("INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES(?,?,?,?,NULL,1)", ("art-design", pid, eid, "asset_design"))
        db.execute("INSERT INTO artifact(id,project_id,episode_id,stage,adopted_version_id,revision) VALUES(?,?,?,?,NULL,1)", ("art-plan", pid, eid, "plan"))
        db.commit()
    v_design = wb.save_manual("art-design", None, design_doc, "d1")
    v_plan = wb.save_manual("art-plan", None, plan_doc, "p1")
    with connect(wb.db_path) as db:
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (v_design["versionId"], "art-design"))
        db.execute("UPDATE artifact SET adopted_version_id=? WHERE id=?", (v_plan["versionId"], "art-plan"))
        wb._sync_asset_needs(db, eid, v_design["versionId"])
        # Simulate prior wrong generation adopted on prop-window-perch and derived_scene using it
        db.execute("UPDATE asset_need SET decision='generate', adopted_version_id=?, generation_requested=0 WHERE episode_id=? AND need_key='prop-window-perch'", (wrong_gen["versionId"], eid))
        db.execute("UPDATE asset_need SET decision='generate', adopted_version_id=?, generation_requested=1 WHERE episode_id=? AND need_key='scene-living-perch'", (derived_scene["versionId"], eid))
        db.commit()

    # Switch product baseline to the 3 uploaded originals
    res = wb.use_uploaded_product(
        eid,
        "prop-window-perch",
        [up1["versionId"], up2["versionId"], up3["versionId"]],
        "cmd-use-upload-1",
    )
    assert res["versionId"] == up1["versionId"]
    assert res["allVersionIds"] == [up1["versionId"], up2["versionId"], up3["versionId"]]
    # Downstream use_project_product must recognize episode_upload baselines without failing catalog lookup
    ref = wb.use_project_product(eid, "prop-window-perch", "cmd-use-proj-upload-1")
    assert ref["versionId"] == up1["versionId"]
    assert ref["origin"] == "episode_upload"
    # Affected dependent need, derived version, and plan segment are flagged
    assert "scene-living-perch" in res["affectedNeeds"]
    assert derived_scene["versionId"] in res["affectedVersions"]
    assert "seg-01" in res["affectedSegments"]

    with connect(wb.db_path) as db:
        # Product need itself is adopted as reuse without regeneration
        need_row = db.execute("SELECT decision, adopted_version_id, generation_requested FROM asset_need WHERE episode_id=? AND need_key='prop-window-perch'", (eid,)).fetchone()
        assert need_row["decision"] == "reuse"
        assert need_row["adopted_version_id"] == up1["versionId"]
        assert need_row["generation_requested"] == 0
        # Impact records created for both asset_design (existing wrong images) and plan
        impacts = [dict(r) for r in db.execute("SELECT kind, target_ref, reason FROM impact WHERE episode_id=? AND kind='product_baseline_change'", (eid,))]
        assert {i["target_ref"] for i in impacts} == {"workflow:asset_design", "workflow:plan"}
        # Prepare a derived batch for scene-living-perch and verify ALL 3 uploaded product angles are attached in real inputs
        dep_need = db.execute("SELECT revision FROM asset_need WHERE episode_id=? AND need_key='scene-living-perch'", (eid,)).fetchone()

    wb._require_stress_clearance = lambda db, ep_id: None
    img_provider = next(iter(wb.image_providers_map))
    batch = wb.prepare_asset_batch(eid, {"scene-living-perch": dep_need["revision"]}, img_provider, "1024x1024", "cmd-batch-1")
    with connect(wb.db_path) as db:
        spec = json.loads(db.execute("SELECT spec FROM image_batch WHERE id=?", (batch["batchId"],)).fetchone()[0])
    sent_inputs = spec["items"][0]["inputs"]
    assert up1["versionId"] in sent_inputs
    assert up2["versionId"] in sent_inputs
    assert up3["versionId"] in sent_inputs


def test_shortcodes_boundaries_and_legacy_compatibility():
    ids = ["uuid-1111-aaaa", "uuid-2222-bbbb", "uuid-3333-cccc"]
    cmap, id_to_code = shortcodes.build_map(ids, prefix="I")
    assert cmap == {"I1": "uuid-1111-aaaa", "I2": "uuid-2222-bbbb", "I3": "uuid-3333-cccc"}
    assert shortcodes.resolve_id("I2", cmap) == "uuid-2222-bbbb"
    # Legacy 36-char ID still accepted without re-dispatch
    assert shortcodes.resolve_id("uuid-3333-cccc", cmap) == "uuid-3333-cccc"
    # Single-target omission boundary: True only with 1 target and no multi-candidate replacement
    assert shortcodes.single_target_omittable(["uuid-1111-aaaa"], ["uuid-1111-aaaa"]) is True
    assert shortcodes.single_target_omittable(["uuid-1111-aaaa"], ["uuid-1111-aaaa", "uuid-2222-bbbb"]) is False
    assert shortcodes.single_target_omittable(["uuid-1111-aaaa", "uuid-2222-bbbb"]) is False

    # 1) imageassess coarse_results: accepts short codes, single-image omission, and legacy raw IDs
    single = imageassess.coarse_results([{"verdict": "usable", "observation": "ok"}], ["uuid-1111-aaaa"])
    assert single[0]["versionId"] == "uuid-1111-aaaa"
    multi = imageassess.coarse_results(
        [
            {"versionId": "I1", "verdict": "usable", "observation": "good"},
            {"versionId": "uuid-2222-bbbb", "verdict": "blocked", "defect": "blur"},
        ],
        ["uuid-1111-aaaa", "uuid-2222-bbbb"],
        code_to_id=cmap,
    )
    assert [m["versionId"] for m in multi] == ["uuid-1111-aaaa", "uuid-2222-bbbb"]

    # 2) continuous_images validate_image_choices & image_choice_decisions with short codes
    ans = {
        "I1": {"action": "use", "reason": "ok"},
        "I2": {"action": "reuse", "reason": "switch to better", "versionId": "I3"},
    }
    errs = validate_image_choices(ans, {"uuid-1111-aaaa", "uuid-2222-bbbb"}, set(ids), set(), [], code_to_id=cmap)
    assert errs == []
    resolved = image_choice_decisions(ans, code_to_id=cmap, valid_ids=set(ids))
    assert resolved["uuid-2222-bbbb"]["versionId"] == "uuid-3333-cccc"


def test_redundant_director_request_omittable_and_auto_filled():
    schema = contracts.stage_dialogue_schema()
    assert "directorRequest" not in schema["required"]
    run = {"id": "run-1", "input_hash": "hash-1", "base_version_id": "base-1"}
    task = {"artifact_id": "art-1"}
    dialogue = {"request": "把第二句改短一点"}
    internal = replyformat.document_to_internal(
        run, task, {"kind": "draft", "reply": "已改短", "fields": {"notes": "新备注"}}, dialogue=dialogue
    )
    assert internal["directorRequest"] == "把第二句改短一点"
    disc = replyformat.document_to_internal(
        run, task, {"kind": "discussion", "reply": '{"ok":true}', "fields": {}}, dialogue=dialogue
    )
    assert disc["directorRequest"] == ""


def test_writing_schemas_require_every_declared_property_for_codex():
    def check(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert set(node.get("required", [])) == set(node.get("properties", {}))
                assert node.get("additionalProperties") is False
            for child in node.values():
                check(child)
        elif isinstance(node, list):
            for child in node:
                check(child)

    check(contracts.writing_schema())
    check(contracts.writing_schema(clarify=True))
    for options in ({}, {"auto": True}, {"readOnly": True}, {"internalJudgment": True}):
        schema = contracts.writing_schema(dict(request="本次请求", **options))
        assert "directorRequest" not in schema["properties"]
        check(schema)
    # The ingestion schema continues to accept legacy replies containing it.
    assert "directorRequest" in contracts.stage_dialogue_schema()["properties"]
