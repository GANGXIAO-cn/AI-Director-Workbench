"""Acceptance tests for 08 storyboard scene-level review (docs/08分镜审核单位改造方案_20261129.md)."""
import json
import pytest

from helpers import Env
from workbench.db import connect, dumps, transaction
from workbench.errors import Rejected
from workbench.executors.fake import review as fake_review
from workbench import boardsegments, planscenes, revisionreview


def _make_two_scene_episode(tmp_path):
    """Build an episode with SC01 (3 segments, 6 shots) and SC02 (1 segment, 2 shots)."""
    env = Env(tmp_path)
    pid, eid = env.new_episode()
    wb = env.wb

    story = dict(
        title="双场连续动作测试",
        synopsis="SC01 到 SC02 连续拿球动作。",
    )
    env.save_adopt(eid, "story", story, "s-story")

    script = dict(
        scenes=[
            dict(id="SC01", heading="客厅拿球 MARKER_SC01_SCRIPT", action="MILO 在客厅三段连续动作 MARKER_SC01_BODY"),
            dict(id="SC02", heading="阳台接球 MARKER_SC02_SCRIPT", action="MILO 在阳台继续拿同一颗球 MARKER_SC02_BODY"),
        ],
        shootingSegments=[
            dict(id="SC01-S01", sceneId="SC01", order=1, duration_ms=6000, summary="第一段"),
            dict(id="SC01-S02", sceneId="SC01", order=2, duration_ms=6000, summary="第二段"),
            dict(id="SC01-S03", sceneId="SC01", order=3, duration_ms=6000, summary="第三段"),
            dict(id="SC02-S01", sceneId="SC02", order=4, duration_ms=8000, summary="第二场第一段"),
        ],
    )
    env.save_adopt(eid, "script", script, "s-script")

    shared_img = env.image(pid, eid, "红球商品原图", "prop")["versionId"]

    plan = dict(
        segments=[
            dict(id="SC01-S01", order=1, strategy="direct", purpose="起手 MARKER_SC01_SEG1"),
            dict(id="SC01-S02", order=2, strategy="direct", purpose="推进 MARKER_SC01_SEG2"),
            dict(id="SC01-S03", order=3, strategy="direct", purpose="末段 MARKER_SC01_SEG3"),
            dict(id="SC02-S01", order=4, strategy="direct", purpose="二场 MARKER_SC02_SEG1"),
        ],
        shots=[
            dict(id="SC01-S01_S01", segment="SC01-S01", order=1, duration_ms=3000, action="SC01首镜 MARKER_SC01_FIRST", origin=dict(scene="SC01", line="l1")),
            dict(id="SC01-S01_S02", segment="SC01-S01", order=2, duration_ms=3000, action="SC01中镜1", origin=dict(scene="SC01", line="l2")),
            dict(id="SC01-S02_S01", segment="SC01-S02", order=3, duration_ms=3000, action="SC01中镜2", origin=dict(scene="SC01", line="l3")),
            dict(id="SC01-S02_S02", segment="SC01-S02", order=4, duration_ms=3000, action="SC01中镜3", origin=dict(scene="SC01", line="l4")),
            dict(id="SC01-S03_S01", segment="SC01-S03", order=5, duration_ms=3000, action="SC01中镜4", origin=dict(scene="SC01", line="l5")),
            dict(id="SC01-S03_S02", segment="SC01-S03", order=6, duration_ms=3000, action="SC01末镜 MARKER_SC01_LAST", origin=dict(scene="SC01", line="l6")),
            dict(id="SC02-S01_S01", segment="SC02-S01", order=7, duration_ms=4000, action="SC02首镜 MARKER_SC02_FIRST", origin=dict(scene="SC02", line="l7")),
            dict(id="SC02-S01_S02", segment="SC02-S01", order=8, duration_ms=4000, action="SC02末镜 MARKER_SC02_LAST", origin=dict(scene="SC02", line="l8")),
        ],
        notes="通用备注",
        productionNoteResponses=[],
    )
    wb.mark_image(
        eid,
        shared_img,
        "required",
        ["SC01-S01_S01", "SC01-S02_S01", "SC01-S03_S02", "SC02-S01_S01"],
        requirement=dict(reason="红球共享参考"),
        command_id="mark-shared-ball",
    )
    pvid, _ = env.save_adopt(eid, "plan", plan, "s-plan-v1")
    return env, pid, eid, pvid, shared_img, script, plan


def test_case1_2_3_scene_review_isolation_single_image_and_no_summary_call(tmp_path):
    """
    Covers acceptance cases 1, 2, and 3:
    - SC01 has 3 segments (6 shots) -> exactly 1 scene review call covering all 3 segments.
    - SC02 has 1 segment (2 shots) -> exactly 1 scene review call.
    - Strict isolation: SC01 request never sees MARKER_SC02_*; SC02 never sees MARKER_SC01_*.
    - Shared image used across 3 shots in SC01 is attached only once with all 3 shot IDs.
    - Final episode summary makes zero extra model calls (total calls == 2).
    """
    env, _, eid, pvid, shared_img, _, _ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    seen_requests = []

    def review_responder(req):
        seen_requests.append(dict(prompt=req.prompt, images=list(req.images)))
        if "SC01" in req.prompt and "分镜-SC01.json" in req.prompt:
            assert "MARKER_SC02_" not in req.prompt
            assert "previousHandoff" not in req.prompt
            assert "nextPreview" not in req.prompt
            assert "neighborScenes" not in req.prompt
            # All 3 segments of SC01 are reviewed together in one scene call
            assert "SC01-S01" in req.prompt and "SC01-S02" in req.prompt and "SC01-S03" in req.prompt
            # Shared image is attached at most once per scene
            assert len(req.images) == 1
            return fake_review(req, "pass", [])
        if "SC02" in req.prompt and "分镜-SC02.json" in req.prompt:
            assert "MARKER_SC01_" not in req.prompt
            assert "previousHandoff" not in req.prompt
            assert "nextPreview" not in req.prompt
            assert "neighborScenes" not in req.prompt
            assert len(req.images) == 1
            return fake_review(req, "pass", [])
        raise AssertionError("Unexpected review prompt: " + req.prompt[:300])

    env.codex.script = [review_responder, review_responder]
    rid = wb.submit_review(pvid, "rev-two-scenes")["runId"]
    env.drain(rid)

    # Exactly 2 scene calls, zero extra summary call
    assert len(seen_requests) == 2

    # Scene progress summary reports 2 scenes passed
    with connect(wb.db_path) as db:
        summary = planscenes.scene_review_summary(db, eid, pvid)
    assert summary["unit"] == "scene"
    assert summary["counts"] == dict(total=2, passed=2, needsRevision=0, pending=0)
    assert [s["sceneId"] for s in summary["scenes"]] == ["SC01", "SC02"]
    assert summary["scenes"][0]["segments"] == ["SC01-S01", "SC01-S02", "SC01-S03"]


def test_case4_5_revision_handoff_no_cross_scene_and_untouched_scene_inherited(tmp_path):
    """
    Covers acceptance cases 4 and 5:
    - Modifying SC01-S03_S02 (SC01's last shot) must NOT pull SC02-S01_S01 as a cross-scene handoff.
    - SC02 stays inherited and untouched.
    - Intra-scene handoff (SC01-S02_S02 -> SC01-S03_S01) is still allowed within SC01.
    """
    env, _, eid, pvid, _, _, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb
    env.codex.script = [
        lambda req: fake_review(req, "pass", []),
        lambda req: fake_review(req, "pass", []),
    ]
    first_rid = wb.submit_review(pvid, "rev-base")["runId"]
    env.drain(first_rid)

    revised = json.loads(json.dumps(plan))
    # Edit only SC01-S03_S02 (the last shot of SC01, adjacent to SC02-S01_S01)
    revised["shots"][5]["action"] = "SC01末镜已修正 MARKER_SC01_LAST_FIXED"

    with connect(wb.db_path) as db:
        payload, record = revisionreview.plan_changes(
            wb, db, eid, plan, revised, ["SC01-S03"], first_rid, None
        )

    assert record["checked"] == ["SC01-S03"]
    assert "SC02-S01" in record["inherited"]
    # Cross-scene shot SC02-S01_S01 MUST NOT appear in handoffs or payload
    handoff_shot_ids = {h["shot"]["id"] for h in payload["handoffs"]}
    assert "SC02-S01_S01" not in handoff_shot_ids
    assert "MARKER_SC02_" not in dumps(payload)


def test_case4_cross_scene_note_material_isolates_each_scene(tmp_path):
    """
    Covers acceptance case 4 (reminder spanning two scenes):
    - Each scene gets its own isolated check call; SC01 never sees MARKER_SC02_* and vice versa.
    """
    env, _, eid, pvid, shared_img, script, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb
    seen_packets = []

    def fake_bounded(cid, kind, key, instruction, packet, validate, stage=None):
        seen_packets.append((key, packet))
        sc = packet["reviewScene"]
        return dict(finding=f"{sc}核对完成"), "basis"

    wb._continuous_bounded_json = fake_bounded
    data = dict(
        notes=[dict(id="P01", note="红球在两场均可见")],
        responses=[],
        assignments={},
        locations=["SC01-S01_S01", "SC02-S01_S01"],
        upstreamStages=[],
        evidenceCatalog=[],
        inspectedSources=[],
        recordContract={},
        previousFailures=[],
        decisions=[],
        segments=plan["segments"],
        shots=plan["shots"],
        scriptScenes=script["scenes"],
        shootingSegments=script["shootingSegments"],
        observations=[
            dict(
                assetVersionId=shared_img,
                binding=dict(role="prop", usage="红球", limitations="", shots=["SC01-S01_S01", "SC01-S02_S01", "SC02-S01_S01"]),
                reference=dict(shots=["SC01-S01_S01", "SC01-S02_S01", "SC02-S01_S01"]),
            )
        ],
        settings=[],
        stageRequirements=[],
    )
    out = boardsegments.note_material(wb, "cid-1", "P01", data, "核实红球", plan)
    assert len(seen_packets) == 2
    assert [p[1]["reviewScene"] for p in seen_packets] == ["SC01", "SC02"]
    assert "MARKER_SC02_" not in dumps(seen_packets[0][1])
    assert "MARKER_SC01_" not in dumps(seen_packets[1][1])
    # Shared image deduped inside SC01 with only SC01 shots
    sc01_obs = seen_packets[0][1]["observations"]
    assert len(sc01_obs) == 1
    assert set(sc01_obs[0]["shots"]) == {"SC01-S01_S01", "SC01-S02_S01"}
    assert len(out["segmentFindings"]) == 2


def test_case6_legacy_segment_cache_does_not_mark_scene_reviewed_and_ambiguous_rejected(tmp_path):
    """
    Covers acceptance case 6:
    - Legacy per-segment cache entry (e.g. 'SC01-S01') must NOT skip SC01 scene review.
    - Scene-level cache ('scene:SC01') IS reused on resume so only SC02 runs.
    - Ambiguous segment missing scene ID when other segments have scenes is rejected (no guessing).
    """
    env, _, eid, pvid, _, script, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb

    # Ambiguous scene assignment must raise Rejected rather than guessing from neighbors
    bad_plan = json.loads(json.dumps(plan))
    bad_plan["segments"].append(dict(id="ORPHAN-S01", order=5, strategy="direct", purpose="无场号"))
    with pytest.raises(Rejected):
        planscenes.resolve_plan_scenes(bad_plan, script)

    # Pre-seed a legacy per-segment cache entry ('SC01-S01') and a scene cache entry ('scene:SC02')
    rid = wb.submit_review(pvid, "rev-resume")["runId"]
    with connect(wb.db_path) as db:
        run_row = db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone()
        tid = run_row["task_id"]
    manifest, _ = wb.store.load_manifest(run_row["manifest_relpath"])
    entries = []
    for item in manifest["inputs"]:
        if item.get("binary"):
            entries.append(dict(item))
        else:
            entries.append(dict(item, text=wb.store.read_blob(item["sha256"]).decode("utf-8")))
    from workbench.storage import canonical, sha256_bytes
    basis = sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))

    with transaction(wb.db_path) as db:
        # Legacy segment-level key must NOT satisfy SC01
        db.execute(
            "INSERT INTO prompt_segment_result VALUES(?,?,?,?)",
            (tid, basis, "SC01-S01", dumps(dict(decision="pass", observations=[], issues=[]))),
        )
        # Scene-level key MUST satisfy SC02
        db.execute(
            "INSERT INTO prompt_segment_result VALUES(?,?,?,?)",
            (
                tid,
                basis,
                planscenes.scene_cache_key("SC02"),
                dumps(dict(sceneId="SC02", segments=["SC02-S01"], decision="pass", observations=[dict(objectId="SC02", versionId=pvid, unit="scene", anchor="SC02", evidence="缓存复用")], issues=[])),
            ),
        )

    called_scenes = []

    def respond_only_sc01(req):
        assert "分镜-SC01.json" in req.prompt
        called_scenes.append("SC01")
        return fake_review(req, "pass", [])

    env.codex.script = [respond_only_sc01]
    env.drain(rid)
    assert called_scenes == ["SC01"]


def test_p1_1_first_review_strips_other_scene_director_decisions_and_note_quotes(tmp_path):
    """P1-1: SC01 review must never see SC02 director decisions or SC02 evidence quotes from a cross-scene reminder."""
    env, pid, eid, _, _, script, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb

    # Record scene-scoped director decisions for SC01 and SC02 separately
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO director_decision(id,episode_id,code,text,origin_stage,origin_kind,origin_ref,scope_kind,scope_value,state,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("dec-1", eid, "D01", "MARKER_DIR_SC01_ONLY", "script", "manual", "ref1", "scenes", dumps(["SC01"]), "active", 1.0),
        )
        db.execute(
            "INSERT INTO director_decision(id,episode_id,code,text,origin_stage,origin_kind,origin_ref,scope_kind,scope_value,state,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("dec-2", eid, "D02", "MARKER_DIR_SC02_ONLY", "script", "manual", "ref2", "scenes", dumps(["SC02"]), "active", 2.0),
        )

    # Add a cross-scene reminder response containing evidence quotes from both SC01 and SC02
    plan_with_note = json.loads(json.dumps(plan))
    plan_with_note["productionNoteResponses"] = [
        dict(
            id="P99",
            owner="plan",
            status="applied",
            whereIds=["SC01-S01_S01", "SC02-S01_S01"],
            reason="跨场红球一致性",
            evidence=[
                dict(whereId="SC01-S01_S01", quote="MARKER_QUOTE_SC01_ONLY"),
                dict(whereId="SC02-S01_S01", quote="MARKER_QUOTE_SC02_ONLY"),
            ],
        )
    ]
    art = env.art(eid, "plan")
    pvid = wb.save_manual(art["id"], art["adopted_version_id"], plan_with_note, "s-plan-p1-1")["versionId"]

    seen = []

    def responder(req):
        if "分镜-SC01.json" in req.prompt:
            assert "MARKER_DIR_SC01_ONLY" in req.prompt
            assert "MARKER_QUOTE_SC01_ONLY" in req.prompt
            assert "MARKER_DIR_SC02_ONLY" not in req.prompt
            assert "MARKER_QUOTE_SC02_ONLY" not in req.prompt
            seen.append("SC01")
            return fake_review(req, "pass", [])
        if "分镜-SC02.json" in req.prompt:
            assert "MARKER_DIR_SC02_ONLY" in req.prompt
            assert "MARKER_QUOTE_SC02_ONLY" in req.prompt
            assert "MARKER_DIR_SC01_ONLY" not in req.prompt
            assert "MARKER_QUOTE_SC01_ONLY" not in req.prompt
            seen.append("SC02")
            return fake_review(req, "pass", [])
        raise AssertionError("Unexpected prompt")

    env.codex.script = [responder, responder]
    env.drain(wb.submit_review(pvid, "rev-p1-1")["runId"])
    assert seen == ["SC01", "SC02"]


@pytest.mark.parametrize("fill_durations", [False, True])
def test_p1_2_expert_ruling_strictly_per_scene_with_zero_cross_scene_final_call(tmp_path, monkeypatch, fill_durations):
    """P1-2: Two scenes with separate issues get 2 isolated expert rulings and 0 cross-scene combined calls."""
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.continuous import UserChange
    from workbench.executors.fake import draft, sections

    env, _, eid, pvid, _, _, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb

    # First review raises one distinct issue in SC01 and one distinct issue in SC02
    def rev_resp(req):
        if "分镜-SC01.json" in req.prompt:
            return dict(
                decision="return",
                observations=[dict(objectId="SC01-S01", unit="segment", anchor="SC01-S01", evidence="SC01首镜")],
                issues=[dict(location=dict(objectId="SC01-S01_S01", versionId=pvid, unit="shot", anchor="动作", evidence="SC01首镜"), category="clarity", settingId=None, decision="return", reason="MARKER_ISSUE_SC01_ONLY")],
            )
        if "分镜-SC02.json" in req.prompt:
            return dict(
                decision="return",
                observations=[dict(objectId="SC02-S01", unit="segment", anchor="SC02-S01", evidence="SC02首镜")],
                issues=[dict(location=dict(objectId="SC02-S01_S01", versionId=pvid, unit="shot", anchor="动作", evidence="SC02首镜"), category="clarity", settingId=None, decision="return", reason="MARKER_ISSUE_SC02_ONLY")],
            )
        raise AssertionError("Unexpected review prompt")

    env.codex.script = [rev_resp, rev_resp]
    env.drain(wb.submit_review(pvid, "rev-p1-2")["runId"])

    cid = run_record(env, eid, stage="plan")
    expert_calls = []
    allowed = {"SC01-S01_S01": ["continuity"], "SC02-S01_S01": ["action"]}
    if fill_durations:
        allowed.pop("SC02-S01_S01")

    def expert_resp(req):
        m = wb.run_manifest(req.run_id)["manifest"]
        expert_calls.append((m.get("judgmentKind"), req.prompt))
        assert m.get("judgmentKind") == "采用决定"
        if "分场 SC01" in req.prompt:
            assert "MARKER_ISSUE_SC01_ONLY" in req.prompt
            assert "MARKER_ISSUE_SC02_ONLY" not in req.prompt
            assert "MARKER_SC02_" not in req.prompt
            return discussion(req, action="revise", segments=["SC01-S01"], reason="只修SC01-S01首镜的衔接",
                              anchors=["SC01-S01_S01"], shotFields={"SC01-S01_S01": ["continuity"]},
                              **({"segmentFields":{"SC01-S01":["duration_ms"]}} if fill_durations else {}))
        if "分场 SC02" in req.prompt:
            assert "MARKER_ISSUE_SC02_ONLY" in req.prompt
            assert "MARKER_ISSUE_SC01_ONLY" not in req.prompt
            assert "MARKER_SC01_" not in req.prompt
            if fill_durations:
                return discussion(req, action="revise", segments=["SC02-S01"], reason="本段只补段总时长",
                                  anchors=["SC02-S01"], segmentFields={"SC02-S01":["duration_ms"]})
            return discussion(req, action="revise", segments=["SC02-S01"], reason="只修SC02-S01首镜的动作",
                              anchors=["SC02-S01_S01"], shotFields={"SC02-S01_S01": ["action"]})
        raise AssertionError("Unexpected cross-scene expert call: " + req.prompt[:400])

    env.codex.script = [expert_resp, expert_resp]
    art = env.art(eid, "plan")
    ver = next(v for v in art["versions"] if v["id"] == pvid)
    with pytest.raises(UserChange):
        wb._stage_ruling(cid, "plan", ver, wb.adoption_gate(pvid))

    # Exactly 2 scene-level expert rulings; ZERO 3rd cross-scene summary/ruling call
    assert len(expert_calls) == 2
    repair = wb._continuous_record(cid)["cursor"]["nextRepair"]
    with env.db() as db:
        order = json.loads(db.execute("SELECT detail FROM ai_decision WHERE id=?", (repair["repairDecision"],)).fetchone()[0])
    assert order["shotFields"] == allowed

    dispatched = []

    def write(req):
        manifest = wb.run_manifest(req.run_id)["manifest"]
        assert manifest["planShotFields"] == allowed
        batch = json.loads(sections(req.prompt)["plan_batch"])
        sid, = [segment["id"] for segment in batch["segments"]]
        dispatched.append(sid)
        rows = [
            dict(id=sid + "_S02", action="越界改邻镜", sound="越界改声音"),
            dict(id=sid + "_S01", action="补清拿球动作", continuity="接上前镜的手部动作", sound="越界改声音", order=99),
        ]
        return draft(req, shots=json.dumps(rows), notes="越界改备注", segments="不是段列表")

    env.codex.script = [write, write]
    accepted = []
    monkeypatch.setattr(wb, "_continuous_adopt", lambda _, stage, vid: accepted.append((stage, vid)))
    wb._expert_repair_step(cid)
    assert dispatched == (["SC01-S01"] if fill_durations else ["SC01-S01", "SC02-S01"])
    stage, vid = accepted[0]
    assert stage == "plan"
    changes = {"SC01-S01_S01": {"continuity": "接上前镜的手部动作"}, "SC02-S01_S01": {"action": "补清拿球动作"}}
    expected = dict(ver["content"], shots=[dict(s, **(changes.get(s["id"], {}) if s["id"] in allowed else {}))
                                         for s in ver["content"]["shots"]])
    if fill_durations:
        assert order["segmentFields"] == {"SC01-S01":["duration_ms"],"SC02-S01":["duration_ms"]}
        expected["segments"] = [dict(s,duration_ms=sum(shot["duration_ms"] for shot in expected["shots"] if shot["segment"]==s["id"]))
                                if s["id"] in order["segmentFields"] else s for s in expected["segments"]]
    assert wb._continuous_version(vid) == expected


def test_duration_only_order_keeps_the_shots_and_edition_without_a_writer(tmp_path):
    from test_continuous_wake import run_record

    env, _, eid, vid, _, _, _ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage="plan")
    sid = "SC01-S01"
    current = wb._continuous_version(vid)
    decision = wb._continuous_log(cid, "plan", "expert_judgment", vid, "仅补段长",
                                  dict(segments=[sid], segmentFields={sid:["duration_ms"]},
                                       shotFields={sid+"_S01":["duration_ms"]}))
    job = wb.create_task(eid,"plan","补当前段长",base_version_id=vid,plan_segments=[sid],repair_decision=decision)
    before = len(env.codex.calls)
    wb.execute_run(job["runId"])
    assert len(env.codex.calls) == before
    version = env.art(eid,"plan")["versions"][-1]
    assert version["source_run_id"] == job["runId"] and version["display_no"] == 1
    assert version["content"] == dict(current, segments=[
        dict(s,duration_ms=6000) if s["id"] == sid else s for s in current["segments"]])


@pytest.mark.parametrize("mixed", [False, True])
def test_segment_prose_order_preserves_other_fields_and_neighbours(tmp_path, mixed):
    from workbench.executors.fake import draft
    from test_continuous_wake import run_record

    env, _, eid, vid, _, _, _ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    cid = run_record(env, eid, stage="plan")
    sid = "SC01-S01"
    shot = sid + "_S01"
    current = wb._continuous_version(vid)
    scope = dict(segments=[sid], segmentFields={sid: ["referenceUse"]})
    if mixed:
        scope["segmentFields"][sid].append("duration_ms")
        scope["shotFields"] = {shot: ["action"]}
    decision = wb._continuous_log(cid, "plan", "expert_judgment", vid, "仅使用已绑定参考", scope)
    job = wb.create_task(eid, "plan", "按专家要求返修", base_version_id=vid, plan_segments=[sid], repair_decision=decision)

    def write(req):
        return draft(req, segments=json.dumps([dict(id=sid, referenceUse="仅使用已绑定参考", order=99, duration_ms=1)]),
                     shots=json.dumps([dict(id=shot, action="推盘", camera="越界")]), notes="越界")

    env.codex.script = [write]
    count = len(env.codex.calls)
    wb.execute_run(job["runId"])
    version = env.art(eid, "plan")["versions"][-1]
    assert version["source_run_id"] == job["runId"] and version["display_no"] == 2
    assert len(env.codex.calls) == count + 1
    patch = dict(referenceUse="仅使用已绑定参考")
    if mixed:
        patch["duration_ms"] = 6000
    assert version["content"] == dict(current,
        segments=[dict(s, **patch) if s["id"] == sid else s for s in current["segments"]],
        shots=[dict(s, action="推盘") if mixed and s["id"] == shot else s for s in current["shots"]])


def test_p1_3_reference_recheck_merges_three_segments_in_same_scene(tmp_path):
    """P1-3: A reminder with mode='reference' touching 3 segments of SC01 makes 1 scene-level reference check call."""
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench import localrevision

    env, _, eid, pvid, _, _, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb
    env.codex.script = [lambda req: fake_review(req, "pass", []), lambda req: fake_review(req, "pass", [])]
    env.drain(wb.submit_review(pvid, "rev-p1-3")["runId"])

    env.save_adopt(
        eid,
        "stress",
        dict(
            retelling="复述",
            scope="本集",
            diagnosis="成立",
            issues=[],
            options=[],
            productionNotes=[dict(id="P01", note="核对SC01三段红球图", sceneIds=["SC01"])],
        ),
        "stress-p1-3",
    )
    cid = run_record(env, eid, stage="plan")
    ref_calls = []

    def resp(req):
        m = wb.run_manifest(req.run_id)["manifest"]
        kind = m.get("judgmentKind")
        if kind == "单条制作提醒核对":
            if not ref_calls:
                return discussion(
                    req,
                    mode="reference",
                    whereIds=["SC01-S01_S01", "SC01-S02_S01", "SC01-S03_S02"],
                    reason="核对SC01三段红球图绑定",
                )
            return discussion(
                req,
                mode="record",
                whereIds=["SC01-S01_S01", "SC01-S02_S01", "SC01-S03_S02"],
                reason="三镜红球绑定均正确",
                evidence=[
                    dict(whereId="SC01-S01_S01", quote="SC01首镜 MARKER_SC01_FIRST"),
                    dict(whereId="SC01-S02_S01", quote="SC01中镜2"),
                    dict(whereId="SC01-S03_S02", quote="SC01末镜 MARKER_SC01_LAST"),
                ],
                response=dict(
                    id="P01",
                    owner="plan",
                    status="applied",
                    whereIds=["SC01-S01_S01", "SC01-S02_S01", "SC01-S03_S02"],
                    reason="三镜红球绑定均正确",
                ),
            )
        if kind == "提醒引用核对":
            ref_calls.append(req.prompt)
            assert "MARKER_SC02_" not in req.prompt
            return discussion(req, action="adopt", reason="SC01三段共用红球图均准确")
        raise AssertionError(f"Unexpected call: {kind}")

    env.codex.script = [resp] * 4
    localrevision.route_note(wb, cid, "plan", pvid, "P01", "核对SC01三段红球图")
    # All 3 segments in SC01 collapsed into a single reference check call
    assert len(ref_calls) == 1


def test_p1_4_legacy_two_known_scenes_with_unmapped_segments_rejected(tmp_path):
    """P1-4: Legacy draft with 2 known script scenes and 2 unmapped segments must raise Rejected, not merge into SC01."""
    script = dict(
        scenes=[
            dict(id="SC01", heading="第一场"),
            dict(id="SC02", heading="第二场"),
        ],
        shootingSegments=[],
    )
    legacy_plan = dict(
        segments=[
            dict(id="SEG_A", order=1, strategy="direct", purpose="未标场号1"),
            dict(id="SEG_B", order=2, strategy="direct", purpose="未标场号2"),
        ],
        shots=[
            dict(id="S1", segment="SEG_A", order=1, duration_ms=5000, action="动作1"),
            dict(id="S2", segment="SEG_B", order=2, duration_ms=5000, action="动作2"),
        ],
    )
    with pytest.raises(Rejected):
        planscenes.resolve_plan_scenes(legacy_plan, script)


def test_p2_5_scene_review_summary_uses_actual_events_and_token_receipts(tmp_path):
    """P2-5: Accounting reflects real dispatch events, cache reuse, and api-dispatch token receipts."""
    env, _, eid, pvid, _, _, _ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    rid = wb.submit_review(pvid, "rev-p2-5")["runId"]

    with connect(wb.db_path) as db:
        run_row = db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone()
        tid = run_row["task_id"]
    manifest, _ = wb.store.load_manifest(run_row["manifest_relpath"])
    entries = [
        dict(item) if item.get("binary") else dict(item, text=wb.store.read_blob(item["sha256"]).decode("utf-8"))
        for item in manifest["inputs"]
    ]
    from workbench.storage import canonical, sha256_bytes
    basis = sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))

    # Seed SC02 scene cache so SC02 is reused and only SC01 is actually dispatched
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO prompt_segment_result VALUES(?,?,?,?)",
            (
                tid,
                basis,
                planscenes.scene_cache_key("SC02"),
                dumps(dict(sceneId="SC02", segments=["SC02-S01"], decision="pass", observations=[dict(objectId="SC02", versionId=pvid, unit="scene", anchor="SC02", evidence="复用")], issues=[])),
            ),
        )

    env.codex.script = [lambda req: fake_review(req, "pass", [])]
    env.drain(rid)

    # Write a real API dispatch receipt in the run directory
    work_dir = wb.store.run_dir(rid) / "review-scene-01" / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "api-dispatch-1.json").write_text(
        dumps(dict(clientRequestId="req-sc01-1", purpose="review", state="completed", usage=dict(prompt_tokens=1234, completion_tokens=567))),
        encoding="utf-8",
    )

    with connect(wb.db_path) as db:
        summary = planscenes.scene_review_summary(db, eid, pvid, store=wb.store)

    # Actual calls == 1 (NOT 2 guessed from scene count!), reused == 1, tokens == 1234 + 567
    assert summary["accounting"]["firstReviewCalls"] == 1
    assert summary["accounting"]["reusedScenes"] == 1
    assert summary["accounting"]["tokens"]["input"] == 1234
    assert summary["accounting"]["tokens"]["output"] == 567
    assert summary["accounting"]["tokens"]["total"] == 1801


def test_cross_scene_route_note_decides_per_scene_with_zero_combined_call(tmp_path):
    """
    End-to-end check for a production reminder spanning SC01 and SC02 (like E35 P02):
    - route_note dispatches exactly 2 isolated per-scene '单条制作提醒核对' calls (SC01 and SC02).
    - Zero combined cross-scene decision call follows.
    - SC01 never sees MARKER_SC02_*; SC02 never sees MARKER_SC01_*.
    - System deterministically merges both scenes' 'record' decisions and writes the registration
      with 0 writer calls and same edition number.
    """
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench import localrevision

    env, _, eid, pvid, _, _, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb
    env.codex.script = [lambda req: fake_review(req, "pass", []), lambda req: fake_review(req, "pass", [])]
    env.drain(wb.submit_review(pvid, "rev-cross-note-e2e")["runId"])

    env.save_adopt(
        eid,
        "stress",
        dict(
            retelling="复述",
            scope="本集",
            diagnosis="成立",
            issues=[],
            options=[],
            productionNotes=[dict(id="P02", note="跨SC01和SC02跟踪红球", sceneIds=["SC01", "SC02"])],
        ),
        "stress-cross-note-e2e",
    )
    cid = run_record(env, eid, stage="plan")
    seen_calls = []

    def responder(req):
        m = wb.run_manifest(req.run_id)["manifest"]
        kind = m.get("judgmentKind")
        seen_calls.append((kind, req.prompt))
        assert kind == "单条制作提醒核对"
        if "分场 SC01" in req.prompt:
            assert "MARKER_SC02_" not in req.prompt
            return discussion(
                req,
                mode="record",
                whereIds=["SC01-S01_S01"],
                reason="SC01首镜已落实红球",
                evidence=[dict(whereId="SC01-S01_S01", quote="SC01首镜 MARKER_SC01_FIRST")],
                response=dict(id="P02", owner="plan", status="applied", whereIds=["SC01-S01_S01"], reason="SC01已落实"),
            )
        if "分场 SC02" in req.prompt:
            assert "MARKER_SC01_" not in req.prompt
            return discussion(
                req,
                mode="record",
                whereIds=["SC02-S01_S01"],
                reason="SC02首镜已落实红球",
                evidence=[dict(whereId="SC02-S01_S01", quote="SC02首镜 MARKER_SC02_FIRST")],
                response=dict(id="P02", owner="plan", status="applied", whereIds=["SC02-S01_S01"], reason="SC02已落实"),
            )
        raise AssertionError("Unexpected cross-scene combined call: " + req.prompt[:300])

    env.codex.script = [responder, responder]
    new_vid = localrevision.route_note(wb, cid, "plan", pvid, "P02", "跨SC01和SC02跟踪红球")

    # Exactly 2 scene calls, ZERO 3rd combined cross-scene model call, ZERO writer call
    assert len(seen_calls) == 2
    merged_doc = wb._continuous_version(new_vid)
    resp_row = next(r for r in merged_doc["productionNoteResponses"] if r["id"] == "P02")
    assert set(resp_row["whereIds"]) == {"SC01-S01_S01", "SC02-S01_S01"}
    assert resp_row["status"] == "applied"


def test_segment_start_end_state_and_shot_quote_satisfy_segment_evidence():
    """Quotes from segment startState/endState or a shot inside the segment satisfy segment-level evidence checks."""
    from workbench import localrevision

    plan = dict(
        segments=[dict(id="SC06-S01", order=1, strategy="direct", startState="小狗四脚在垫外叼鸭", endState="女主人已拿起地垫")],
        shots=[dict(id="SC06-S01_S05", segment="SC06-S01", order=1, duration_ms=3000, action="女主人拿起空出的地垫")],
        productionNoteResponses=[],
    )
    data = dict(cards=[], segments=plan["segments"], shots=plan["shots"])
    scope = dict(
        field="productionNoteResponses",
        id="P02",
        whereIds=["SC06-S01", "SC06-S01_S05"],
        expectedResponse=dict(id="P02", owner="plan", status="applied", whereIds=["SC06-S01", "SC06-S01_S05"], reason="已落实"),
    )
    # 1) Exact quote from segment endState + shot action passes
    merged1 = localrevision.merge(
        plan,
        dict(
            productionNoteResponses=[
                dict(
                    id="P02",
                    owner="plan",
                    status="applied",
                    whereIds=["SC06-S01", "SC06-S01_S05"],
                    reason="已落实",
                    evidence=[
                        dict(whereId="SC06-S01", quote="女主人已拿起地垫"),
                        dict(whereId="SC06-S01_S05", quote="女主人拿起空出的地垫"),
                    ],
                )
            ]
        ),
        scope,
        data,
        "rep-1",
        "plan",
    )
    assert merged1["productionNoteResponses"][0]["status"] == "applied"

    # 2) Exact quote from shot inside SC06-S01 also satisfies SC06-S01 without redundant duplicate quote
    merged2 = localrevision.merge(
        plan,
        dict(
            productionNoteResponses=[
                dict(
                    id="P02",
                    owner="plan",
                    status="applied",
                    whereIds=["SC06-S01", "SC06-S01_S05"],
                    reason="已落实",
                    evidence=[dict(whereId="SC06-S01_S05", quote="女主人拿起空出的地垫")],
                )
            ]
        ),
        scope,
        data,
        "rep-1",
        "plan",
    )
    assert merged2["productionNoteResponses"][0]["status"] == "applied"


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("replace_segment", [False, True])
def test_scene_registration_retains_other_scene_and_resumes(tmp_path, monkeypatch, mixed, replace_segment):
    from test_continuous_wake import run_record
    from test_revision_review import discussion
    from workbench.executors.fake import draft

    env, _, eid, _, _, _, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb
    report, _ = env.save_adopt(eid, "stress", dict(retelling="复述", scope="本集", diagnosis="成立",
        issues=[], options=[], productionNotes=[dict(id="P07", note="保持两猫体型", sceneIds=["SC01", "SC02"])]), "scene-report")
    first, second = "SC01-S01_S01", "SC02-S01_S01"
    previous_second = "SC02-S01" if replace_segment else second
    parts = [dict(whereIds=[first], reason="第一场抱毯"), dict(whereIds=[previous_second], reason="第二场推球")]
    note = dict(id="P07", status="applied", owner="plan", reportVersionId=report, whereIds=[first, previous_second],
                reason="第一场抱毯\n第二场推球", reasonParts=parts,
                evidence=[dict(whereId=first, quote="SC01首镜"), dict(whereId=second, quote="SC02首镜")])
    art = env.art(eid, "plan")
    vid = wb.save_manual(art["id"], art["adopted_version_id"], dict(plan, productionNoteResponses=[note]), "scene-draft")["versionId"]
    requests = []

    def review(req):
        scene = "SC01" if "分镜-SC01.json" in req.prompt else "SC02"
        requests.append(scene)
        assert ("第一场抱毯" if scene == "SC01" else "第二场推球") in req.prompt
        assert ("第二场推球" if scene == "SC01" else "第一场抱毯") not in req.prompt
        shot = first if scene == "SC01" else second
        return dict(decision="return", observations=[dict(objectId=shot, unit="shot", anchor=shot, evidence="镜头")],
                    issues=[dict(location=dict(objectId=shot, versionId=vid, unit="shot", anchor=shot, evidence="镜头"),
                                 category="clarity", settingId=None, decision="return", reason="核对本镜")])
    env.codex.script = [review, review]
    env.drain(wb.submit_review(vid, "scene-note-review")["runId"])
    assert requests == ["SC01", "SC02"]
    cid = run_record(env, eid, stage="plan")
    calls = []
    def expert(req):
        if "分场 SC01" in req.prompt:
            calls.append("SC01")
            if mixed:
                return discussion(req, action="revise", reason="只改第一镜动作", segments=["SC01-S01"],
                                  shotFields={first:["action"]})
            return discussion(req, action="adopt", reason="第一场保持")
        assert "分场 SC02" in req.prompt and "第一场抱毯" not in req.prompt
        calls.append("SC02")
        if replace_segment:
            assert "owner=prompts" in req.prompt and "status=reassign" in req.prompt
            packet_text = req.prompt.replace(" ", "")
            assert '"owner":"plan"' in packet_text and '"status":"applied"' in packet_text
            targets = [second, "SC02-S01_S02"]
            return discussion(req, action="revise", reason="段级登记收窄到本场两镜", segments=[], manuscriptChange=False,
                              obsoleteWhereIds=[dict(id="P07", whereIds=[previous_second], reason="以两镜为准")],
                              localEdit=dict(field="productionNoteResponses", id="P07", whereIds=targets,
                                             expectedResponse=dict(id="P07", owner="保持原登记", status="保持原登记",
                                                                   whereIds=targets, reason="窝外推球，窝内伏低")))
        return discussion(req, action="revise", reason="只改登记", segments=[], manuscriptChange=False,
                          localEdit=dict(field="productionNoteResponses", id="P07", whereIds=[second],
                                         expectedResponse=dict(id="P07", status="applied", owner="保持原负责人",
                                                               whereIds=[second], reason="窝外推球，窝内伏低")))
    env.codex.script = [expert, expert]
    ver = next(v for v in env.art(eid, "plan")["versions"] if v["id"] == vid)
    from workbench.continuous import UserChange
    with pytest.raises(UserChange):
        wb._stage_ruling(cid, "plan", ver, wb.adoption_gate(vid))
    assert calls == ["SC01", "SC02"]
    repair = wb._continuous_record(cid)["cursor"]["nextRepair"]
    assert (repair.get("segments") or []) == (["SC01-S01"] if mixed else [])
    written = []
    def write(req):
        written.append("SC01-S01")
        return draft(req, shots=json.dumps([dict(id=first, action="轻轻抬爪")]))
    env.codex.script = [write] if mixed else []
    finished = []
    def record_adoption(c, s, v, *, registration_only=False):
        assert registration_only is (not mixed)
        finished.append(v)
    monkeypatch.setattr(wb, "_continuous_adopt", record_adoption)
    # Resume the same persisted expert order from its original pre-write cursor.
    wb._expert_repair_step(cid)
    before_replay = len(env.codex.calls)
    wb._continuous_cursor(cid, nextRepair=repair)
    wb._expert_repair_step(cid)
    assert len(env.codex.calls) == before_replay and finished[0] == finished[1]
    assert written == (["SC01-S01"] if mixed else [])
    result = wb._continuous_version(finished[0])
    assert result["shots"] == [dict(s, action="轻轻抬爪") if mixed and s["id"]==first else s for s in plan["shots"]]
    assert result["segments"] == plan["segments"]
    amended, = result["productionNoteResponses"]
    expected_locations = [first, second, "SC02-S01_S02"] if replace_segment else [first, second]
    assert amended["owner"] == "plan" and amended["status"] == "applied"
    assert amended["whereIds"] == expected_locations
    assert amended["reason"] == "第一场抱毯\n窝外推球，窝内伏低" and note["evidence"][0] in amended["evidence"]
    current = next(v for v in env.art(eid,"plan")["versions"] if v["id"]==finished[0])
    assert current["display_no"] == ver["display_no"] + int(mixed)


def test_board_note_handoff_and_retired_locations():
    from workbench import boardnotes

    old = dict(id="P07", owner="plan", status="applied", whereIds=["seg-07"], reason="原段级说明")
    current = dict(shots=[dict(id="S03", segment="seg-07", action="拉门")], segments=[dict(id="seg-07")])
    basis = dict(notes=[dict(id="P07")], stages={}, reportVersionId="report")
    def edit(**assignment):
        return dict(id="P07", whereIds=["S03"], expectedResponse=dict(
            id="P07", whereIds=["S03"], reason="09 负责画面文字拼写", **assignment))
    allowed = {"seg-07", "S03"}
    transfer = edit(owner="prompts", status="reassign")
    transfer["obsoleteWhereIds"] = ["seg-07"]
    assert boardnotes.prepare_scene_edit(transfer, [], old, allowed) == []
    saved, = boardnotes.apply_edits([old], current, [transfer], basis)[boardnotes.FIELD]
    assert (saved["owner"], saved["status"], saved["whereIds"]) == ("prompts", "reassign", ["S03"])

    unchanged = edit()
    assert boardnotes.prepare_scene_edit(unchanged, ["seg-07"], old, allowed) == []
    assert unchanged["expectedResponse"]["owner"] == "plan" and unchanged["expectedResponse"]["status"] == "applied"
    assert unchanged["obsoleteWhereIds"] == ["seg-07"]
    errors = boardnotes.prepare_scene_edit(edit(owner="storyboard_design", status="pending"), [], old, allowed)
    assert "plan/applied" in errors[0] and "reassign" in errors[0]
    for obsolete in ([dict(id="P08", whereIds=["seg-07"])], ["seg-06"], ["S03"]):
        assert boardnotes.prepare_scene_edit(edit(), obsolete, old, allowed)
    assert boardnotes.prepare_scene_edit(edit(), ["seg-06"], dict(old, whereIds=["seg-06", "seg-07"]), allowed)


def test_legacy_registration_reads_only_matching_draft_batches():
    import sqlite3
    from workbench import boardnotes
    from workbench.productionnotes import merge_segment_responses
    db = sqlite3.connect(":memory:")
    db.executescript("""
        create table version(id,base_id,source_run_id);
        create table run(id,task_id);
        create table prompt_segment_progress(run_id,basis);
        create table prompt_segment_result(task_id,basis,fields);
        insert into version values('current','first',null),('first',null,'run');
        insert into run values('run','draft');
        insert into prompt_segment_progress values('run','selected');
    """)
    parts = [dict(id="P07", owner="plan", status="applied", whereIds=[sid], reason=reason, reportVersionId="report")
             for sid, reason in (("s1","抱毯"),("s2","推球"))]
    for i, entry in enumerate(parts):
        db.execute("insert into prompt_segment_result values(?,?,?)", ("draft","selected", json.dumps(dict(
            segment=dict(order=i), meta=dict(productionNoteResponses=[entry])))))
    rows = merge_segment_responses(parts)
    scoped = boardnotes.with_saved_parts(db, "current", rows)
    assert boardnotes.project(scoped, {"s2"})[0]["reason"] == "推球"
    newer = [dict(rows[0], reason="导演已改写整条")]
    assert boardnotes.with_saved_parts(db, "current", newer) == newer
    assert "reason" not in boardnotes.project(newer, {"s2"})[0]


def test_expert_rechecks_only_citations_proven_to_belong_to_another_scene():
    from copy import deepcopy
    from workbench.boardsegments import _filter_scene_issues
    notes = [dict(id="P09", owner="plan", status="applied", whereIds=["a","b","c"], reasonParts=[
        dict(whereIds=["a"], reason="举杯，平视对方"),
        dict(whereIds=["b"], reason="接住杯子，坐回椅子"),
        dict(whereIds=["c"], reason="站在门边")])]
    def issue(anchor):
        return dict(loc=dumps(dict(objectId="a", unit="shot", anchor=anchor, evidence="保存的独审原文")),
                    reason="独审决定", blocking=True)
    issues = [issue('P09 reason：“接住杯子……坐回椅子”'), issue('镜头的站位'), issue('P09 reason：“举杯”'),
              issue('P09 reason：“站在门边”'), issue('P09 reason：“无法查证的旧文字”')]
    original = deepcopy(issues)
    local = {"a":"SC1","b":"SC2","c":"SC1"}
    result = _filter_scene_issues(issues, {"a"}, notes, "SC1", local)
    updated = json.loads(result[0]["loc"])
    assert updated["evidence"] == "P09：举杯，平视对方" and result[0]["blocking"] and updated["objectId"]=="a"
    assert result[1:] == original[1:] and issues == original
    # An unknown origin or a fragment also attested in this scene cannot invalidate the review.
    assert _filter_scene_issues(issues, {"a"}, notes, "SC1", {"a":"SC1"}) == original
    notes[0]["reasonParts"][0]["reason"] = notes[0]["reasonParts"][1]["reason"]
    assert _filter_scene_issues(issues[:1], {"a"}, notes, "SC1", local) == original[:1]


def test_scene_reference_projects_only_the_delivery_copy():
    from copy import deepcopy
    from workbench.boardsegments import _scene_reference
    original = dict(assetVersionId="ref", binding=dict(shots=["X"], observation="蓝色上衣。身份基准：不能证明 SC02 举杯，SC03 拍桌。正面无图案。"),
                    adoptedUses=[dict(scene_ids=["SC02","SC03"], description="同一身份"),
                                 dict(scene_ids=["SC02"], description="举杯专用")],
                    reference=dict(shots=["X"], usage="人物身份"))
    before = deepcopy(original)
    row = _scene_reference(original, "SC03", ["SC02","SC03"])
    text = row["binding"]["observation"]
    assert "举杯" not in str(row) and all(s in text for s in ["蓝色上衣","身份基准","正面无图案"])
    assert row["adoptedUses"] == [dict(scene_ids=["SC03"], description="同一身份")]
    assert row["reference"] == original["reference"] and original == before
