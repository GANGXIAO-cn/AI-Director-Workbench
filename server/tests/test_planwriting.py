"""Tests for batched 08 plan writing with system-owned IDs, ordering, and checkpoint resume."""
import json

import pytest

from helpers import Env
from workbench import acting, rhythm, shooting, shotrefs, timeline
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import draft, sections
from workbench.planwriting import group_batches


def make_shooting_episode(tmp_path, seg_specs, *, silent_roles=(), strict_schema=True, initial_assets=True):
    env = Env(tmp_path)
    pid, eid = env.new_episode()
    env.adopt_story(eid)
    if silent_roles:
        with env.db() as db:
            prod = json.loads(db.execute("SELECT production FROM project WHERE id=?", (pid,)).fetchone()[0])
            prod["silentRoles"] = list(silent_roles)
            db.execute("UPDATE project SET production=? WHERE id=?", (json.dumps(prod, ensure_ascii=False), pid))
    scenes_seen = []
    for s in seg_specs:
        sc = s.get("sceneId")
        if sc and sc not in scenes_seen:
            scenes_seen.append(sc)
    scenes = [dict(id=sc, heading=f"场景 {sc}", action=f"{sc} 动作正文，主角完成推进。") for sc in (scenes_seen or ["S01"])]
    env.save_adopt(eid, "characters", dict(characters=[
        dict(id="milo", name="MILO", identity="橘猫", goal="拿到目标", behavior="灵活直立"),
        dict(id="woman", name="女主人", identity="年轻女性", goal="追回猫咪", behavior="快步追赶"),
    ]), "chars")
    env.save_adopt(eid, "treatment", dict(scenes=[dict(id=sc, heading=f"场景 {sc}", event="推进", result="结果") for sc in (scenes_seen or ["S01"])], durationBudget="分段预算"), "treat")
    env.save_adopt(eid, "script", dict(scenes=scenes, shootingSegments=seg_specs), "script-with-segs")
    if initial_assets:
        env.prepare_stage(eid, "plan")
        env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=[
            dict(id="lobster_platter", kind="prop", title="龙虾餐盘", description="金属盘上的大龙虾", imagePrompt="龙虾盘", sceneIds=scenes_seen[:1]),
            dict(id="tour_bus", kind="scene", title="双层观光大巴", description="红色敞篷双层大巴", imagePrompt="大巴", sceneIds=scenes_seen[1:]),
        ]), "assets")
    env.codex.calls.clear()
    env.codex.strict_schema = strict_schema
    return env, pid, eid


def test_each_shooting_segment_is_one_dispatch():
    # Replicate E25's 9-scene / 28-segment layout.
    counts = [("S01", 2), ("S02", 2), ("S03", 3), ("S04", 4), ("S05", 4), ("S06", 2), ("S07", 4), ("S08", 4), ("S09", 3)]
    segs = []
    n = 0
    for sc, k in counts:
        for _ in range(k):
            n += 1
            segs.append(dict(id=f"SEG{n:02d}", order=n, sceneId=sc, duration_ms=9000))
    batches = group_batches(segs)
    assert [len(b) for b in batches] == [1] * 28
    assert sum(len(b) for b in batches) == 28

    # Several segments in one scene still have independent checkpoints.
    big_scene = [dict(id=f"SEG{i:02d}", order=i, sceneId="S01", duration_ms=8000) for i in range(1, 8)]
    assert [len(b) for b in group_batches(big_scene)] == [1] * 7

    # Legacy segments without scene IDs keep the same dispatch boundary.
    no_scene = [dict(id=f"SEG{i:02d}", order=i, duration_ms=8000) for i in range(1, 8)]
    assert [len(b) for b in group_batches(no_scene)] == [1] * 7


def test_system_assigns_unique_ids_orders_and_rewrites_index_refs(tmp_path):
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=6000, action="S01 第一段动作"),
        dict(id="SEG02", order=2, sceneId="S01", duration_ms=6000, action="S01 第二段九宫格"),
        dict(id="SEG03", order=3, sceneId="S02", duration_ms=5000, action="S02 第三段动作"),
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb

    def responder(req):
        batch = json.loads(sections(req.prompt)["plan_batch"])
        segs_out, shots_out = [], []
        for s in batch["segments"]:
            sid = s["id"]
            if sid == "SEG01":
                segs_out.append(dict(id=sid, order=999, strategy="flex", purpose="开场"))
                # Intentionally omit/repeat ids and wrong orders to prove system owns numbering.
                shots_out.extend([
                    dict(id="DUP", segment=sid, order=99, rhythmShot="WRONG", duration_ms=3000,
                         camera="中景", action="女主人冲向门口", attention="女主人", txtAnchor="女主人冲向门口",
                         continuity="起镜", visibleRoles=["woman"], propStates={"lobster_platter": "完整放桌上"},
                         dialogueCues=[dict(speaker="woman", text="Wait up!", direction="急促", offset_ms=100, pause_ms=200, mode="words", rate=150, throughShotIndex=2)]),
                    dict(id="DUP", segment=sid, order=1, duration_ms=3000, continuation="same",
                         camera="跟拍", action="女主人挥手喊停", attention="女主人挥手", txtAnchor="女主人挥手喊停",
                         continuity="接前镜", visibleRoles=["woman"], propStates={}),
                ])
            elif sid == "SEG02":
                segs_out.append(dict(
                    id=sid, order=888, strategy="grid", purpose="九宫格速切",
                    gridPrompt="三行三列高空吊篮速切",
                    cells=[dict(shotIndex=(i % 2) + 1, visual=f"第{i+1}格画面") for i in range(9)],
                ))
                shots_out.extend([
                    dict(segment=sid, duration_ms=3000, camera="俯拍", action="MILO勾走餐盘", attention="龙虾盘", txtAnchor="MILO勾走餐盘",
                         continuity="承接SEG01", visibleRoles=["milo"], propStates={"lobster_platter": "被勾入吊篮"}),
                    dict(segment=sid, duration_ms=3000, camera="特写", action="MILO抱住龙虾盘", attention="MILO", txtAnchor="MILO抱住龙虾盘",
                         continuity="稳住", visibleRoles=["milo"], propStates={"lobster_platter": "抱在怀中"}),
                ])
            else:
                segs_out.append(dict(id=sid, order=777, strategy="flex", purpose="跳上大巴"))
                shots_out.extend([
                    dict(id="DUP", segment=sid, order=1, duration_ms=3000, camera="全景", action="吊篮逼近大巴", attention="大巴", txtAnchor="吊篮逼近大巴",
                         continuity="承接SEG02", visibleRoles=["milo"], propStates={}),
                    dict(id="DUP", segment=sid, order=1, duration_ms=2000, camera="近景", action="MILO稳稳落座", attention="MILO", txtAnchor="MILO稳稳落座",
                         continuity="收束", visibleRoles=["milo"], propStates={}),
                ])
        return draft(req, segments=json.dumps(segs_out, ensure_ascii=False), shots=json.dumps(shots_out, ensure_ascii=False))

    env.codex.script = [responder] * 3
    job = wb.create_task(eid, "plan", "设计分镜", command_id="plan-create")
    wb.execute_run(job["runId"])

    assert len(env.codex.calls) == 3
    art = env.art(eid, "plan")
    assert art["versions"], "should save assembled plan version"
    plan = art["versions"][-1]["content"]

    # System-owned segment ids & orders
    assert [(s["id"], s["order"]) for s in plan["segments"]] == [("SEG01", 1), ("SEG02", 2), ("SEG03", 3)]
    # System-owned shot ids & monotonic global order 1..6
    assert [s["id"] for s in plan["shots"]] == ["SEG01_S01", "SEG01_S02", "SEG02_S01", "SEG02_S02", "SEG03_S01", "SEG03_S02"]
    assert [s["order"] for s in plan["shots"]] == [1, 2, 3, 4, 5, 6]
    # System-rewritten dialogueCues.throughShot and grid cells.shotId
    assert plan["shots"][0]["dialogueCues"][0]["throughShot"] == "SEG01_S02"
    assert "throughShotIndex" not in plan["shots"][0]["dialogueCues"][0]
    seg02 = plan["segments"][1]
    assert [c["shotId"] for c in seg02["cells"]] == ["SEG02_S01" if i % 2 == 0 else "SEG02_S02" for i in range(9)]
    assert all("shotIndex" not in c for c in seg02["cells"])
    # Origin scene defaulted from shootingSegments
    assert [s["origin"]["scene"] for s in plan["shots"]] == ["S01", "S01", "S01", "S01", "S02", "S02"]
    # Full downstream validation passes with zero errors
    assert timeline.check(plan) == []
    assert acting.report(plan)["errors"] == []
    assert shooting.writing_problems("plan", plan, {"shootingSegments": specs}) == []
    assert len(shotrefs.board_rows(plan)) == 6
    assert wb.adoption_gate(art["versions"][-1]["id"])["formatErrors"] == []


@pytest.mark.parametrize('failure', ['timeout', 'submission_unknown'])
def test_checkpoint_resume_skips_completed_batches_and_passes_handoff(tmp_path, failure):
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="第一段"),
        dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="第二段"),
        dict(id="SEG03", order=3, sceneId="S03", duration_ms=5000, action="第三段"),
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    seen_batches = []
    handoffs = {}

    def ok_batch(req):
        batch = json.loads(sections(req.prompt)["plan_batch"])
        seen_batches.append(batch["segmentIds"])
        handoffs[batch["segmentIds"][0]] = batch.get("previousHandoff")
        sid = batch["segmentIds"][0]
        return draft(
            req,
            segments=json.dumps([dict(id=sid, strategy="flex", purpose=sid)], ensure_ascii=False),
            shots=json.dumps([
                dict(segment=sid, duration_ms=3000, camera="中景", action=f"{sid}起", attention="主角", txtAnchor=f"{sid}起",
                     continuity="起", visibleRoles=["milo"], propStates={"lobster_platter": f"{sid}状态"}),
                dict(segment=sid, duration_ms=2000, camera="近景", action=f"{sid}落", attention="主角", txtAnchor=f"{sid}落",
                     continuity=f"{sid}结尾衔接", visibleRoles=["milo"], propStates={"lobster_platter": f"{sid}收尾"}),
            ], ensure_ascii=False),
        )

    # Batch 1 succeeds, Batch 2 times out!
    def interrupted(req):
        if failure == 'submission_unknown':
            (req.workdir / 'api-dispatch-1.json').write_text(json.dumps(dict(
                state='submitted', provider='api:test', clientRequestId='original',
                transportError='RemoteProtocolError', errorPhase='response_body')))
        return ExecOutcome(False, error_class=failure, diagnostic='connection interrupted')
    env.codex.script = [ok_batch, interrupted]
    job = wb.create_task(eid, "plan", "分段分镜", command_id="plan-ckpt")
    wb.execute_run(job["runId"])

    with env.db() as db:
        saved = [r[0] for r in db.execute("SELECT segment FROM prompt_segment_result ORDER BY segment")]
    assert saved == ["SEG01"]
    tasks = env.art(eid, "plan")["tasks"]
    assert tasks[0]["runs"][0]["segmentProgress"]["saved"] == {"SEG01": "2 镜"}

    # Retry resumes from SEG02 without re-running SEG01, and passes SEG01's ending handoff!
    env.codex.script = [ok_batch, ok_batch]
    if failure == 'submission_unknown':
        from workbench.errors import Conflict
        with pytest.raises(Conflict):
            wb.retry_run(job['runId'])
    retry = wb.retry_run(job["runId"], command_id="plan-ckpt-retry", resubmit_unknown=failure == 'submission_unknown')
    wb.execute_run(retry["runId"])

    assert seen_batches == [["SEG01"], ["SEG02"], ["SEG03"]]
    assert handoffs["SEG02"]["segmentId"] == "SEG01"
    assert handoffs["SEG02"]["lastShotId"] == "SEG01_S02"
    assert handoffs["SEG02"]["propStates"] == {"lobster_platter": "SEG01收尾"}
    assert handoffs["SEG03"]["lastShotId"] == "SEG02_S02"
    plan = env.art(eid, "plan")["versions"][-1]["content"]
    assert [s["id"] for s in plan["segments"]] == ["SEG01", "SEG02", "SEG03"]
    assert [s["order"] for s in plan["shots"]] == [1, 2, 3, 4, 5, 6]


def test_scoped_plan_revision_preserves_untouched_segments(tmp_path):
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="第一段"),
        dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="第二段"),
        dict(id="SEG03", order=3, sceneId="S03", duration_ms=5000, action="第三段"),
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    job = wb.create_task(eid, "plan", "首版分镜", command_id="plan-v1")
    wb.execute_run(job["runId"])
    art = env.art(eid, "plan")
    v1 = art["versions"][-1]
    wb.adopt(art["id"], v1["id"], None, "adopt-v1")

    env.codex.calls.clear()
    rev = wb.create_task(eid, "plan", "仅修改 SEG02 镜头", base_version_id=v1["id"], plan_segments=["SEG02"], command_id="plan-v2")
    wb.execute_run(rev["runId"])

    assert len(env.codex.calls) == 1
    sent_batch = json.loads(sections(env.codex.calls[0].prompt)["plan_batch"])
    assert sent_batch["segmentIds"] == ["SEG02"]
    v2 = env.art(eid, "plan")["versions"][-1]["content"]
    assert [s["id"] for s in v2["segments"]] == ["SEG01", "SEG02", "SEG03"]
    assert [s for s in v2["shots"] if s["segment"] == "SEG01"] == [s for s in v1["content"]["shots"] if s["segment"] == "SEG01"]
    assert [s for s in v2["shots"] if s["segment"] == "SEG03"] == [s for s in v1["content"]["shots"] if s["segment"] == "SEG03"]
    assert [s["order"] for s in v2["shots"]] == list(range(1, len(v2["shots"]) + 1))


def test_document_mode_and_batch_validation_repair(tmp_path):
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="第一段"),
        dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="第二段"),
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs, silent_roles=["milo"], strict_schema=False)
    wb = env.wb

    def doc_batch(sid, bad=False):
        def fn(req):
            shots = [
                dict(segment=sid, duration_ms=3000, camera="中景", action=f"{sid}动作1", attention="猫", txtAnchor=f"{sid}1",
                     continuity="起", visibleRoles=["milo"], propStates={},
                     **({"dialogueCues": [dict(speaker="milo", text="Meow!", offset_ms=0, pause_ms=0, mode="words", rate=150)]} if bad else {})),
                dict(segment=sid, duration_ms=2000, camera="近景", action=f"{sid}动作2", attention="猫", txtAnchor=f"{sid}2",
                     continuity="落", visibleRoles=["milo"], propStates={}),
            ]
            return dict(segments=[dict(id=sid, strategy="flex", purpose=sid)], shots=shots)
        return fn

    # SEG01 passes immediately; SEG02 fails attempt 1 due to silentRole 'milo' speaking, then succeeds on repair attempt 2!
    env.codex.script = [doc_batch("SEG01"), doc_batch("SEG02", bad=True), doc_batch("SEG02", bad=False)]
    job = wb.create_task(eid, "plan", "文档模式分段分镜", command_id="plan-doc")
    wb.execute_run(job["runId"])

    assert len([r for r in env.codex.calls if r.purpose!='expert_rule']) == 3
    assert "无对白角色" in env.codex.calls[2].prompt
    plan = env.art(eid, "plan")["versions"][-1]["content"]
    assert [s["id"] for s in plan["shots"]] == ["SEG01_S01", "SEG01_S02", "SEG02_S01", "SEG02_S02"]
    assert wb.adoption_gate(env.art(eid, "plan")["versions"][-1]["id"])["formatErrors"] == []


@pytest.mark.parametrize("bad_quote", [False, True])
def test_production_notes_and_decisions_merged_across_batches(tmp_path, monkeypatch, bad_quote):
    from workbench.continuous import Halt
    from test_continuous_wake import run_record
    from workbench.db import transaction
    from workbench import productionnotes
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="第一段动作"),
        dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="第二段动作"),
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    # Add a director decision and a stress report with 2 production notes assigned to plan.
    wb.add_decision(eid, "镜头保持普通家猫体型比例", "plan", "episode", [], command_id="d1")
    stress_vid, _ = env.save_adopt(eid, "stress", dict(
        retelling="主角推进并收束。", scope="已采用剧本", diagnosis="无硬伤",
        issues=[], options=[],
        productionNotes=[
            dict(id="P01", note="SEG01 拆清杠杆动作", sceneIds=["S01"]),
            dict(id="P02", note="SEG02 保持体型比例", sceneIds=["S02"]),
        ],
    ), "stress-notes")
    env.save_adopt(eid, "asset_design", dict(
        strategy="lightweight",
        assets=[dict(id="lobster_platter", kind="prop", title="龙虾盘", description="龙虾盘", imagePrompt="龙虾盘")],
        productionNoteResponses=[
            dict(id="P01", reportVersionId=stress_vid, owner="plan", status="assigned", reason="交由08分镜拆镜"),
            dict(id="P02", reportVersionId=stress_vid, owner="plan", status="assigned", reason="交由08分镜控比例"),
        ],
    ), "assets-assign")

    seen_remaining = {}
    def responder(req):
        batch = json.loads(sections(req.prompt)["plan_batch"])
        sid = batch["segmentIds"][0]
        seen_remaining[sid] = (batch.get("remainingRequiredProductionNotes"), batch.get("remainingRequiredDecisions"))
        handoff=json.loads(sections(req.prompt)["production_note_assignments"])
        assert [n["id"] for n in handoff["notes"]]==["P01" if sid=="SEG01" else "P02"]
        assert "remainingRequired" not in req.prompt and "alreadyApplied" not in req.prompt
        extra = {"decisionNotes": json.dumps([dict(decision="D01", status="applied", where=["SH1"],
                                                   quote=f"{sid}保持家猫比例")], ensure_ascii=False)}
        if sid == "SEG01":
            extra["productionNoteResponses"] = json.dumps([dict(id="P01", owner="acting", status="applied", whereIds=["SH1"], reason="已在首镜拆清")], ensure_ascii=False)
        else:
            extra["productionNoteResponses"] = json.dumps([dict(id="P02", owner="plan", status="applied", whereIds=["SEG02"], reason="已在第二段落实")], ensure_ascii=False)
        return draft(
            req,
            segments=json.dumps([dict(id=sid, strategy="flex", purpose=sid)], ensure_ascii=False),
            shots=json.dumps([
                dict(id="SH1", segment=sid, duration_ms=3000, camera="中景", action=f"{sid}保持家猫比例", attention="猫", txtAnchor=f"{sid}比例",
                     continuity="起", visibleRoles=["milo"], propStates={}),
                dict(id="SH2", segment=sid, duration_ms=2000, camera="近景", action=f"{sid}收尾", attention="猫", txtAnchor=f"{sid}收尾",
                     continuity="落", visibleRoles=["milo"], propStates={}),
            ], ensure_ascii=False),
            **extra,
        )

    def bad_second_quote(req):
        reply = responder(req)
        field = next(c for c in reply["changes"] if c["field"] == "decisionNotes")
        note, = json.loads(field["value"])
        field["value"] = json.dumps([dict(note, quote="本段没有这句")], ensure_ascii=False)
        return reply

    env.codex.script = [responder, bad_second_quote if bad_quote else responder]
    job = wb.create_task(eid, "plan", "分段分镜带提醒与决定", command_id="plan-notes")
    cid = run_record(env, eid, stage="plan")
    wb._continuous_cursor(cid, queue=[job["runId"]])
    with monkeypatch.context() as m:
        m.setattr(wb, "_precheck", lambda *args: ["决定 D01 的落点重复"])
        with pytest.raises(Halt):
            wb._continuous_execute(cid)
    stopped = wb._continuous_record(cid)
    assert stopped["state"] == "failed" and not stopped["cursor"]["blocks"]
    assert "分镜已保存" in stopped["reason"]
    assert "引文不在本稿中" not in env.codex.calls[-1].prompt
    assert len([r for r in env.codex.calls if r.purpose!='expert_rule']) == 2
    # Reopen the same frozen checkpoints, including the location form saved by old builds.
    with transaction(wb.db_path) as db:
        db.execute("""UPDATE prompt_segment_result SET fields=json_set(fields, '$.meta.decisionNotes[0].where',
                   json_array('SEG01_S01')) WHERE segment='SEG01'""")
        wb._claim_resume(db, cid)
    wb._continuous_execute(cid)
    assert len([r for r in env.codex.calls if r.purpose!='expert_rule']) == 2
    assert not wb._continuous_record(cid)["cursor"]["queue"]

    assert seen_remaining["SEG01"] == (None, None)
    assert seen_remaining["SEG02"] == (None, None)
    ver = env.art(eid, "plan")["versions"][-1]
    plan = ver["content"]
    assert wb.adoption_gate(ver["id"])["formatErrors"] == []
    with env.db() as db:
        basis = productionnotes.context(db, eid)
    assert productionnotes.check("plan", plan, basis, coverage=False) == []
    p01 = next(r for r in plan["productionNoteResponses"] if r["id"] == "P01")
    assert p01["owner"] == "plan" and p01["reportVersionId"] == stress_vid and p01["whereIds"] == ["SEG01_S01"]
    note, = plan["decisionNotes"]
    assert note["where"] == "SEG01_S01" and note["quote"] == "SEG01保持家猫比例"
    if bad_quote:
        assert "additionalEvidence" not in note and "本段没有这句" not in str(plan)
    else:
        assert note["additionalEvidence"] == [dict(where="SEG02_S01", quote="SEG02保持家猫比例")]
    from workbench.decisions import check_decision_notes
    mismatched = dict(note, additionalEvidence=[dict(where="SEG02_S01", quote=note["quote"])])
    errors = check_decision_notes([dict(code="D01")], "plan", dict(plan, decisionNotes=[mismatched]), plan)
    assert errors == ["SEG02_S01：决定 D01 的引文不在本稿中"]


def test_batched_plan_review_scopes_images_checkpoints_and_aggregates(tmp_path, monkeypatch):
    from workbench.images import png_bytes
    from test_plan_review_images import detailed_png
    from workbench import imageassess
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="S01 第一段"),
        dict(id="SEG02", order=2, sceneId="S01", duration_ms=5000, action="S01 第二段"),
        dict(id="SEG03", order=3, sceneId="S02", duration_ms=5000, action="S02 第三段"),
        dict(id="SEG04", order=4, sceneId="S02", duration_ms=5000, action="S02 第四段"),
        dict(id="SEG05", order=5, sceneId="S03", duration_ms=5000, action="S03 第五段"),
        dict(id="SEG06", order=6, sceneId="S03", duration_ms=5000, action="S03 第六段"),
    ]
    env, pid, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    job = wb.create_task(eid, "plan", "起草六段分镜", command_id="plan-6seg")
    wb.execute_run(job["runId"])
    plan_ver = env.art(eid, "plan")["versions"][-1]
    plan_vid = plan_ver["id"]

    # Register two distinct images: img_s01 bound only to SEG01_S01, img_s03 bound only to SEG05_S01.
    img_s01 = wb.register_asset(pid, "场景一参考", png_bytes(16, 16, (200, 50, 50)), "scene", episode_id=eid)["versionId"]
    img_s03 = wb.register_asset(pid, "场景三参考", detailed_png(), "scene", episode_id=eid)["versionId"]
    wb.mark_image(eid, img_s01, "required", enabled=True, requirement=dict(reason="S01参考"), shot_ids=["SEG01_S01"], command_id="mark1")
    wb.mark_image(eid, img_s03, "required", enabled=True, requirement=dict(reason="S03参考"), shot_ids=["SEG05_S01"], command_id="mark3")

    seen_batches = []
    seen_images = {}

    def batch_reviewer(req):
        rev_doc = json.loads(sections(req.prompt)["reviewed_version"])
        segs = rev_doc["reviewedSegments"]
        seen_batches.append(segs)
        seen_images[segs[0]] = [p.name for p in req.images]
        if 'SEG05' in segs:
            from PIL import Image
            image_path = next(p for p in req.images if img_s03 in p.name)
            assert image_path.suffix == '.jpg' and image_path.name in req.prompt
            with Image.open(image_path) as image:
                assert image.size == (1600, 800)
        # Intentionally omit versionId / send wrong runId to verify system-owned enforcement.
        issues = []
        if "SEG03" in segs:
            issues = [dict(
                location=dict(objectId="SEG03_S01", versionId="WRONG", unit="shot", anchor="动作", evidence="原句"),
                category="continuity", settingId="nonexistent_setting", decision="return", reason="SEG03首镜衔接需微调",
            )]
        return dict(
            schemaVersion=1, kind="review", runId="WRONG", inputFingerprint="WRONG",
            reviewedVersionId="WRONG", **{"pass": "wrong"},
            decision="pass",  # system should coerce to 'return' when issues non-empty
            observations=[dict(objectId=segs[0], versionId="WRONG", unit="segment", anchor=segs[0], evidence=f"已审 {segs[0]}")],
            issues=issues,
        )

    # Resume at the first unfinished scene after a timeout.
    env.codex.script = [batch_reviewer, lambda req: ExecOutcome(False, error_class="timeout", diagnostic="timeout")]
    rev_job = wb.submit_review(plan_vid, "plan-rev-1")
    # Simulate a pre-fix request, then resume with the new compression policy.
    # Saved scenes must retain the same basis and must not be reviewed again.
    with monkeypatch.context() as before_fix:
        before_fix.setattr(imageassess, 'assess_attachment', lambda name, data, **kw: imageassess.image_attachment(name, data))
        wb.execute_run(rev_job["runId"])
    assert seen_batches == [["SEG01", "SEG02"]]

    env.codex.script = [batch_reviewer] * 2
    retry = wb.retry_run(rev_job["runId"], command_id="plan-rev-retry")
    wb.execute_run(retry["runId"])

    assert seen_batches == [["SEG01", "SEG02"], ["SEG03", "SEG04"], ["SEG05", "SEG06"]]
    # Only the images actually bound to each scene are attached.
    assert any(img_s01 in n for n in seen_images["SEG01"]) and not any(img_s03 in n for n in seen_images["SEG01"])
    assert seen_images["SEG03"] == []
    assert any(img_s03 in n for n in seen_images["SEG05"]) and not any(img_s01 in n for n in seen_images["SEG05"])

    gate = wb.adoption_gate(plan_vid)
    assert gate["review"] is not None
    assert gate["review"]["decision"] == "return"
    with env.db() as db:
        obs = json.loads(db.execute("SELECT observations FROM review WHERE id=?", (gate["review"]["id"],)).fetchone()[0])
        issues = [dict(r) for r in db.execute("SELECT loc,reason FROM issue WHERE review_id=?", (gate["review"]["id"],))]
    assert {o["objectId"] for o in obs} == {"SEG01", "SEG03", "SEG05"}
    assert all(o["versionId"] == plan_vid for o in obs)
    assert len(issues) == 1 and "SEG03首镜衔接需微调" in issues[0]["reason"]


def test_resume_old_review_with_selected_model_and_saved_batch(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    specs = [dict(id=f'SEG0{i}', order=i, sceneId='S01' if i <= 4 else 'S02',
                  duration_ms=5000, action=f'动作{i}') for i in range(1, 6)]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    wb.execute_run(wb.create_task(eid, 'plan', '起草')['runId'])
    art = env.art(eid, 'plan')
    vid = art['versions'][-1]['id']
    env.ag.isolation = 'session'
    env.ag.reads_images = True
    def old_failure(req):
        (req.workdir.parent / f'raw-response-{req.attempt}.txt').write_text(
            '⚠ Individual quota reached. Resets in 1h46m9s.')
        return ExecOutcome(False, error_class='schema', diagnostic='回复不是可解析的 JSON')
    def batch_ok(req):
        return dict(decision='pass', observations=[dict(evidence='已核对此批分镜')], issues=[])
    env.ag.script = [batch_ok] + [old_failure, old_failure]
    rid = wb.submit_review(vid, 'review-old', provider='antigravity')['runId']
    wb.execute_run(rid)
    assert len(env.ag.calls) == 3
    cid = run_record(env, eid, stage='plan', runId=rid)
    wb._continuous_cursor(cid, queue=[rid], ownedRuns=[rid])
    wb._continuous_update(cid, state='failed', reason='分段独审校验失败')
    wb.save_stage_executor(art['id'], 'review', 'codex', 'replacement')
    # Stop the offline fixture at the completed review, before any subsequent production stages.
    monkeypatch.setattr(wb, '_advance_continuous', wb._continuous_execute)
    env.codex.calls.clear()
    env.codex.script = [batch_ok]
    wb.resume_continuous(cid, command_id='review-resume')
    assert [(req.purpose, req.model) for req in env.codex.calls] == [('review', 'replacement')]
    req, = env.codex.calls
    assert json.loads(sections(req.prompt)['reviewed_version'])['reviewedSegments'] == ['SEG05']
    assert 'Individual quota reached' not in req.prompt
    assert wb.adoption_gate(vid)['review']


@pytest.mark.parametrize("action", ["adopt", "revise"])
def test_plan_stage_ruling_uses_compact_summary_and_issue_details(tmp_path, action, monkeypatch):
    from workbench.db import dumps, new_id, transaction
    from workbench.stressrepairs import adopted
    specs = [
        dict(id=f"SEG0{i}", order=i, sceneId=f"S0{(i+1)//2}", duration_ms=5000, action=f"第{i}段动作")
        for i in range(1, 7)
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    job = wb.create_task(eid, "plan", "起草六段分镜", command_id="plan-ruling-6")
    wb.execute_run(job["runId"])
    plan_ver = env.art(eid, "plan")["versions"][-1]
    plan_vid = plan_ver["id"]

    # Create a continuous run and a review with one issue on SEG04_S01.
    with transaction(wb.db_path) as db:
        cid = new_id()
        cursor = dict(base=adopted(db, eid), ownedRuns=[], queue=[], attempts={}, rounds={}, stressReports=0,
                      userStamp=wb._continuous_user_stamp(db, eid, []))
        db.execute("INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (cid, eid, "delivery", "running", dumps(cursor), wb.clock(), wb.clock()))

    def one_issue_review(req):
        rev_doc = json.loads(sections(req.prompt)["reviewed_version"])
        segs = rev_doc["reviewedSegments"]
        issues = [dict(
            location=dict(objectId="SEG04_S01", versionId=plan_vid, unit="shot", anchor="动作", evidence="原句"),
            category="source", settingId=None, decision="return", reason="SEG04_S01 细节可优化",
        )] if "SEG04" in segs else []
        return dict(
            schemaVersion=1, kind="review", runId=req.run_id, inputFingerprint="x",
            reviewedVersionId=plan_vid, **{"pass": "plan"}, decision="return" if issues else "pass",
            observations=[dict(objectId=segs[0], versionId=plan_vid, unit="segment", anchor=segs[0], evidence="已审")],
            issues=issues,
        )

    env.codex.script = [one_issue_review] * 6
    rev_job = wb.submit_review(plan_vid, "plan-rev-ruling")
    wb.execute_run(rev_job["runId"])
    gate = wb.adoption_gate(plan_vid)

    env.codex.calls.clear()
    assert gate["blocking"]
    history = {"plan:采用决定": [dict(method=m, reason="之前的局部修法") for m in ("patch","simplify","rebuild")]}
    wb._continuous_cursor(cid, repairHistory=history)
    reason = "当前版本已经交代清楚" if action == "adopt" else "SEG04 首镜只调整收盘时的落脚动作"
    def expert(req):
        scene = json.loads(sections(req.prompt)["judgment_materials"])["reviewScene"]
        answer = dict(action=action, reason=reason) if scene == "S02" else dict(action="adopt", reason="本场已核对")
        if answer["action"] == "revise":
            answer.update(segments=["SEG04"], anchors=["SEG04_S01"], shotFields={"SEG04_S01": ["action"]})
        return dict(draft(req), kind="discussion", changes=[], directorRequest="",
                    reply=json.dumps(answer))
    env.codex.script = [expert] * 3
    if action == "revise":
        from workbench.continuous import UserChange
        with pytest.raises(UserChange):
            wb._stage_ruling(cid, "plan", plan_ver, gate)
    else:
        assert wb._stage_ruling(cid, "plan", plan_ver, gate) == f"S01：本场已核对；S02：{reason}；S03：本场已核对"
    assert len(env.codex.calls) == 3
    for i, request in enumerate(env.codex.calls, 1):
        mat = json.loads(sections(request.prompt)["judgment_materials"])
        scene = f"S0{i}"
        segment_ids = [s["id"] for s in specs if s["sceneId"] == scene]
        assert mat["revisionHistory"]["completedRounds"] == 3
        assert mat["reviewScene"] == scene and "content" not in mat and "planSummary" not in mat
        assert [s["id"] for s in mat["scriptScenes"]] == [scene]
        assert [s["id"] for s in mat["scriptSegments"]] == segment_ids
        assert [s["id"] for s in mat["segments"]] == segment_ids
        assert mat["shots"] == [s for s in plan_ver["content"]["shots"] if s["segment"] in segment_ids]
        assert [o["objectId"] for o in mat["review"]["observations"]] == [segment_ids[0]]
        assert [o["reason"] for o in mat["issues"]] == (["SEG04_S01 细节可优化"] if i == 2 else [])
    if action == "adopt":
        assert wb.adoption_gate(plan_vid)["adoptable"]
        wb._adopt(env.art(eid,"plan")["id"], plan_vid, None, "expert-adopt", False, actor="ai", continuous_id=cid)
        assert env.art(eid,"plan")["adopted_version_id"] == plan_vid
        # The same completed manuscript keeps its original review and ruling.
        env.codex.script = [one_issue_review] * 6
        wb.execute_run(wb.submit_review(plan_vid, "new-pass", task_id=job["taskId"])["runId"])
        assert wb.submit_review(plan_vid,"same-review")["runId"]==rev_job["runId"]
        assert wb.adoption_gate(plan_vid)["adoptable"]
    else:
        rec=wb._continuous_record(cid)
        assert rec["state"] == "running"
        repair=rec["cursor"]["nextRepair"]
        assert (repair["reason"], repair["segments"], repair["baseVersionId"]) == ("S02：" + reason, ["SEG04"], plan_vid)
        # Exercise the actual scoped writer, stopping the fixture before the next judgment.
        monkeypatch.setattr(wb, "_continuous_adopt", lambda *args: None)
        env.codex.script = [lambda req: draft(req, shots=json.dumps([dict(id="SEG04_S01", action="阿福落脚站稳。")]))]
        wb._expert_repair_step(cid)
        new=env.art(eid,"plan")["versions"][-1]
        assert new["base_id"] == plan_vid
        writer=[r for r in env.codex.calls if r.kind=="draft" and "plan_batch" in sections(r.prompt)][-1]
        assert json.loads(sections(writer.prompt)["plan_batch"])["segmentIds"] == ["SEG04"]
        assert "SEG04_S01 细节可优化" not in sections(writer.prompt).get("request","")


def test_plan_ruling_requires_an_explicit_scope_for_each_repair_segment():
    from workbench.planwriting import ruling_scope_errors

    plan = {"shots": [{"id": "S01", "segment": "A"}, {"id": "S02", "segment": "B"}]}
    assert ruling_scope_errors(plan, dict(segments=["A"], anchors=["S01"]))
    assert ruling_scope_errors(plan, dict(segments=["A", "B"], shotFields={"S01": ["continuity"]}))
    assert ruling_scope_errors(plan, dict(segments=["A"], shotFields={"S01": ["order"]}))
    assert ruling_scope_errors(plan, dict(segments=["A"], shotFields={"S02": ["continuity"]}))
    assert ruling_scope_errors(plan, dict(segments=["A"], segmentFields={"B":["duration_ms"]}))
    assert ruling_scope_errors(plan, dict(segments=["A"], segmentFields={"A":["action"]}))
    assert not ruling_scope_errors(plan, dict(segments=["A"], segmentFields={"A":["duration_ms"]}))
    assert not ruling_scope_errors(plan, dict(segments=["A", "B"], shotFields={"S01": ["continuity"]}, wholeSegments=["B"]))


def test_duration_order_guard_multishot_retime_and_no_silent_drop():
    from workbench.planwriting import duration_repair_scope, patch_shot_fields, ruling_scope_errors

    specs = [{"id": "seg-04", "duration_ms": 6000}]
    shots = [
        {"id": "seg-04_S01", "segment": "seg-04", "duration_ms": 2000, "action": "进门"},
        {"id": "seg-04_S02", "segment": "seg-04", "duration_ms": 2000, "action": "两猫炸毛"},
        {"id": "seg-04_S03", "segment": "seg-04", "duration_ms": 2000, "action": "压低身体"},
    ]
    plan_ok = {"segments": [{"id": "seg-04", "duration_ms": 6000}], "shots": shots}
    plan_missing = {"segments": [{"id": "seg-04"}], "shots": shots}

    # Segment total already matches 6000ms -> reject segmentFields duration backfill & lone shot retime
    assert ruling_scope_errors(plan_ok, dict(segments=["seg-04"], segmentFields={"seg-04": ["duration_ms"]}), specs=specs)
    assert ruling_scope_errors(plan_ok, dict(segments=["seg-04"], shotFields={"seg-04_S01": ["duration_ms"]}), specs=specs)
    with pytest.raises(ValueError, match="无需补段总时长"):
        duration_repair_scope(plan_ok, {"seg-04": ["duration_ms"]}, {"seg-04_S01": ["duration_ms"]}, specs)

    # Genuine missing segment total -> still allowed and backfilled
    assert not ruling_scope_errors(plan_missing, dict(segments=["seg-04"], segmentFields={"seg-04": ["duration_ms"]}), specs=specs)

    # Multi-shot retime (2+2+2 -> 3+1+2) is allowed even though S03 keeps 2000ms
    scope = {"seg-04_S01": ["duration_ms"], "seg-04_S02": ["duration_ms"], "seg-04_S03": ["duration_ms"]}
    assert not ruling_scope_errors(plan_ok, dict(segments=["seg-04"], shotFields=scope), specs=specs)
    updated = patch_shot_fields(shots, [
        {"id": "seg-04_S01", "duration_ms": 3000},
        {"id": "seg-04_S02", "duration_ms": 1000},
        {"id": "seg-04_S03", "duration_ms": 2000},
    ], scope)
    assert [s["duration_ms"] for s in updated] == [3000, 1000, 2000]

    # Non-integer 1500ms and zero-change retimes are still rejected
    with pytest.raises(ValueError, match="duration_ms 格式无效"):
        patch_shot_fields(shots, [
            {"id": "seg-04_S01", "duration_ms": 3000},
            {"id": "seg-04_S02", "duration_ms": 1500},
            {"id": "seg-04_S03", "duration_ms": 1500},
        ], scope)
    with pytest.raises(ValueError, match="未收到点名镜头的实际修改"):
        patch_shot_fields(shots, [
            {"id": "seg-04_S01", "duration_ms": 2000},
            {"id": "seg-04_S02", "duration_ms": 2000},
            {"id": "seg-04_S03", "duration_ms": 2000},
        ], scope)
    # Ordinary text edits still require every named shot to change
    with pytest.raises(ValueError, match="未收到点名镜头的实际修改"):
        patch_shot_fields(shots, [
            {"id": "seg-04_S01", "action": "缓慢进门"},
            {"id": "seg-04_S02", "action": "两猫炸毛"},
        ], {"seg-04_S01": ["action"], "seg-04_S02": ["action"]})


def test_dialogue_duration_extension_blocked_before_writer_dispatch(tmp_path):
    from workbench import shooting
    from workbench.planwriting import ruling_scope_errors

    specs = [
        dict(id="SEG04", order=1, sceneId="SC04", duration_ms=6000, action="女主人完整说出两句英文台词"),
        dict(id="SEG05", order=2, sceneId="SC04", duration_ms=5000, action="两猫转头看门口"),
    ]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    init_job = wb.create_task(eid, "plan", "起草分镜", command_id="plan-init-dlg")
    wb.execute_run(init_job["runId"])
    plan_doc = env.art(eid, "plan")["versions"][-1]["content"]
    # Normalize SEG04 to three 2000ms shots (6000ms total) with spoken dialogue on shot 1,
    # and keep SEG05 untouched at 5000ms (3000 + 2000).
    base_shot04 = next(s for s in plan_doc["shots"] if s["segment"] == "SEG04")
    base_shot05 = next(s for s in plan_doc["shots"] if s["segment"] == "SEG05")
    shots = [
        dict(base_shot04, id="SEG04_S01", order=1, duration_ms=2000,
             dialogueCues=[dict(speaker="woman", text="Wait right there, Milo! Don't touch that bowl!", mode="reading", read_ms=2600)]),
        dict(base_shot04, id="SEG04_S02", order=2, duration_ms=2000, action="MILO愣住", dialogueCues=[]),
        dict(base_shot04, id="SEG04_S03", order=3, duration_ms=2000, action="LEO退后", dialogueCues=[]),
        dict(base_shot05, id="SEG05_S01", order=4, duration_ms=3000, action="两猫转头", dialogueCues=[]),
        dict(base_shot05, id="SEG05_S02", order=5, duration_ms=2000, action="门口静默", dialogueCues=[]),
    ]
    seg04 = dict(next(s for s in plan_doc["segments"] if s["id"] == "SEG04"), duration_ms=6000)
    seg05 = dict(next(s for s in plan_doc["segments"] if s["id"] == "SEG05"), duration_ms=5000)
    plan_doc = dict(plan_doc, segments=[seg04, seg05], shots=shots)
    plan_vid, _ = env.save_adopt(eid, "plan", plan_doc, "plan-6s-5s")
    shot1_id = "SEG04_S01"

    # 1) Exceeding 15000ms hard cap MUST be rejected at ruling validation!
    over_cap = dict(
        segments=["SEG04"],
        segmentDurations={"SEG04": 16000},
        shotFields={shot1_id: ["duration_ms"]},
    )
    over_errs = ruling_scope_errors(plan_doc, over_cap, specs=specs)
    assert over_errs and any("15000" in e for e in over_errs)

    extension = dict(segments=["SEG04"], reason="估计两秒说不完",
                     segmentDurations={"SEG04":7000}, shotFields={shot1_id:["duration_ms"]})
    assert ruling_scope_errors(plan_doc, extension, specs=specs)
    from test_continuous_wake import run_record
    from workbench.db import dumps, new_id, transaction
    from workbench.errors import Rejected
    cid = run_record(env, eid, stage="plan")
    decision = new_id()
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)",
                   (decision,cid,eid,"plan","expert_judgment",plan_vid,extension["reason"],
                    dumps(dict(decision="revise", **extension)),1.0))
    with env.db() as db:
        def dispatched():
            return db.execute("SELECT count(*) FROM run r JOIN task t ON t.id=r.task_id "
                              "WHERE t.episode_id=? AND t.stage='plan' AND r.purpose='revise'",(eid,)).fetchone()[0]
        before = dispatched()
        with pytest.raises(Rejected,match="已采用段长"):
            wb.create_task(eid,"plan",extension["reason"],base_version_id=plan_vid,
                           command_id="stale-duration-order",repair_decision=decision)
        assert dispatched() == before
    revised = wb._continuous_version(plan_vid)
    from workbench import unifiedmethods, revisionreview
    pack = unifiedmethods.load()
    for stage in ("acting", "plan", "plan_review"):
        materials = [pack["texts"][key] for key in pack["stages"][stage]]
        assert "仍不足就延长" not in "".join(materials) + revisionreview.PLAN_THRESHOLD

    # 3) Over-cap board (16000ms) must still be caught by shooting.writing_problems!
    bad_board = json.loads(json.dumps(revised))
    bad_board["segments"][0]["duration_ms"] = 16000
    bad_board["shots"].extend([
        dict(bad_board["shots"][0], id=f"SEG04_S{i}", order=10 + i, duration_ms=3000)
        for i in range(4, 7)
    ])
    assert shooting.writing_problems("plan", bad_board, {"shootingSegments": specs})


def test_resume_hands_unexecutable_duration_order_back_to_expert(tmp_path):
    from workbench.continuous import UserChange
    from workbench.db import dumps, new_id, transaction
    from workbench.stressrepairs import adopted

    specs = [dict(id="SEG04", order=1, sceneId="SC04", duration_ms=6000, action="进门放袋")]
    env, _, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    job = wb.create_task(eid, "plan", "起草分镜", command_id="plan-init-unexec")
    wb.execute_run(job["runId"])
    plan_vid = env.art(eid, "plan")["versions"][-1]["id"]
    with transaction(wb.db_path) as db:
        doc = json.loads(db.execute("SELECT content FROM version WHERE id=?", (plan_vid,)).fetchone()[0])
        doc["segments"][0]["duration_ms"] = 6000
        db.execute("UPDATE version SET content=? WHERE id=?", (dumps(doc), plan_vid))

    # Create a queued/paused old revise task via a real persisted repair_decision with unexecutable duration scope
    cid = new_id()
    dec_id = new_id()
    with transaction(wb.db_path) as db:
        cursor = dict(
            base=adopted(db, eid), ownedRuns=[], queue=[], attempts={}, rounds={},
            stressReports=0, stage="plan", progressStage="plan",
        )
        db.execute(
            "INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,pause_requested,created_at,updated_at,mode,scope) "
            "VALUES(?,?,?,?,?,?,0,1,1,'full','[]')",
            (cid, eid, "delivery", "running", dumps(cursor), ""),
        )
        db.execute(
            "INSERT INTO ai_decision VALUES(?,?,?,?,?,?,?,?,NULL,?)",
            (dec_id, cid, eid, "plan", "expert_judgment", plan_vid, "旧不可执行时长单",
             dumps(dict(decision="revise", segments=["SEG04"],
                        segmentFields={"SEG04": ["duration_ms"]},
                        shotFields={"SEG04_S01": ["duration_ms"]})), 1.0),
        )
    rev = wb.create_task(
        eid, "plan", "旧不可执行时长单", base_version_id=plan_vid, command_id="plan-rev-unexec",
        plan_segments=["SEG04"], repair_decision=dec_id,
    )
    rid = rev["runId"]
    wb._continuous_cursor(cid, ownedRuns=[rid], queue=[rid])

    before_calls = len(env.codex.calls)
    before_versions = len(env.art(eid, "plan")["versions"])
    with pytest.raises(UserChange):
        wb._continuous_execute(cid)
    # 0 writer dispatches, 0 duplicate versions, queued unexecutable run stopped, cursor hands back to scene expert!
    assert len(env.codex.calls) == before_calls
    assert len(env.art(eid, "plan")["versions"]) == before_versions
    rec = wb._continuous_record(cid)
    assert rec["cursor"]["queue"] == [] and rec["cursor"]["resumePlanBase"] == plan_vid


def test_required_bindings_runs_in_batches_of_six(tmp_path):
    from workbench.db import dumps, new_id, transaction
    from workbench.images import png_bytes
    from workbench.stressrepairs import adopted
    specs = [
        dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="第一段"),
        dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="第二段"),
    ]
    env, pid, eid = make_shooting_episode(tmp_path, specs)
    wb = env.wb
    job = wb.create_task(eid, "plan", "起草分镜", command_id="plan-bind-batch")
    wb.execute_run(job["runId"])
    art = env.art(eid, "plan")
    plan_vid = art["versions"][-1]["id"]
    wb.adopt(art["id"], plan_vid, None, "adopt-bind-batch")

    # Register 8 required agent-selected images so _continuous_required_bindings splits into 6 + 2!
    vids = []
    for i in range(8):
        vid = wb.register_asset(pid, f"道具{i+1}", png_bytes(16, 16, (10 * i, 100, 150)), "prop", episode_id=eid)["versionId"]
        wb.mark_image(eid, vid, "required", enabled=True, requirement=dict(reason=f"道具{i+1}"), command_id=f"req-img-{i}")
        with transaction(wb.db_path) as db:
            db.execute("UPDATE required_image_details SET details=json_set(details,'$.selectedBy','agent') WHERE choice_id=(SELECT id FROM image_choice WHERE episode_id=? AND asset_version_id=? AND mark='required')", (eid, vid))
        vids.append(vid)

    with transaction(wb.db_path) as db:
        cid = new_id()
        cursor = dict(base=adopted(db, eid), ownedRuns=[], queue=[], attempts={}, rounds={}, stressReports=0,
                      userStamp=wb._continuous_user_stamp(db, eid, []))
        db.execute("INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                   (cid, eid, "delivery", "running", dumps(cursor), wb.clock(), wb.clock()))

    batch_sizes = []
    def bind_reply(req):
        mat = json.loads(sections(req.prompt)["judgment_materials"])
        batch_sizes.append(len(mat["images"]))
        bindings = [dict(needKey=img["needKey"], versionId=img["versionId"], shotIds=[img["candidateShotIds"][0]], reason="本镜可见", unresolvedReason="") for img in mat["images"]]
        return dict(draft(req), kind="discussion", changes=[], directorRequest="", reply=json.dumps(dict(bindings=bindings), ensure_ascii=False))

    env.codex.script = [bind_reply, bind_reply]
    wb._continuous_required_bindings(cid)
    assert batch_sizes == [6, 2]
    assert len(wb._continuous_record(cid)["cursor"]["materialJudgments"]) == 8


def test_manual_revision_reviews_each_changed_segment_and_inherits_rest(tmp_path):
    specs = [dict(id=f"SEG0{i}",order=i,sceneId="S01",duration_ms=5000,action=f"动作{i}") for i in range(1,4)]
    env, _, eid = make_shooting_episode(tmp_path,specs)
    wb = env.wb
    env.drain(wb.create_task(eid,"plan","起草")["runId"])
    art = env.art(eid,"plan")
    base = art["versions"][-1]
    env.drain(wb.submit_review(base["id"],"initial")["runId"])
    first = wb.adoption_gate(base["id"])["review"]["id"]
    shots = [dict(s,action=s["action"]+"，落脚后看门。") if s["segment"] != "SEG02" else s
             for s in base["content"]["shots"]]
    vid = wb.save_manual(art["id"],base["id"],dict(shots=shots),"local-manual")["versionId"]
    seen = []
    def reviewer(req):
        packet=json.loads(sections(req.prompt)["reviewed_version"])
        segs=packet["reviewedSegments"]
        assert set(packet["before"])==set(packet["after"])==set(segs)
        seen.append(segs)
        return dict(decision="pass",observations=[dict(objectId=segs[0],evidence="本场通过")],issues=[])
    env.codex.script = [reviewer]
    job=wb.submit_review(vid,"recheck")
    env.drain(job["runId"])
    assert seen==[["SEG01","SEG03"]]
    assert wb.run_manifest(job["runId"])["manifest"]["firstReviewId"]==first
    assert wb.adoption_gate(vid)["review"]["decision"]=="pass"


def test_e46_frozen_duration_order_and_queued_recovery(tmp_path):
    from test_continuous_wake import run_record
    from workbench.continuous import UserChange
    from workbench.errors import Rejected

    env = Env(tmp_path)
    case = env.full_episode(segments={'SEG04':[2000,2000,2000]},through_plan=True,deliver=False)
    wb, eid = env.wb, case['eid']
    vid = env.art(eid,'plan')['adopted_version_id']
    cid = run_record(env,eid,stage='plan',progressStage='plan')
    fields = {s['id']:['duration_ms'] for s in case['plan']['shots']}
    reason = '凭文字估时，将三镜调整为 3＋1.5＋1.5 秒'
    detail = dict(decision='revise',segments=['SEG04'],shotFields=fields)
    decision = wb._continuous_log(cid,'plan','expert_judgment',vid,reason,detail)
    def counts():
        with env.db() as db:
            return db.execute('SELECT count(*) FROM task WHERE episode_id=?',(eid,)).fetchone()[0], sum(
                len(ex.calls) for ex in wb.executors.values() if hasattr(ex,'calls'))
    before = counts()
    with pytest.raises(Rejected,match='文字估时'):
        wb.create_task(eid,'plan',reason,base_version_id=vid,plan_segments=['SEG04'],repair_decision=decision)
    assert counts() == before
    # Reconstitute a pre-upgrade, already queued task using the original decision and frozen input.
    with env.db() as db:
        db.execute("UPDATE ai_decision SET reason='合法整秒重排' WHERE id=?",(decision,))
    job = wb.create_task(eid,'plan',reason,base_version_id=vid,plan_segments=['SEG04'],repair_decision=decision)
    with env.db() as db:
        db.execute("UPDATE ai_decision SET reason=? WHERE id=?",(reason,decision))
    wb._continuous_cursor(cid,queue=[job['runId']])
    queued = counts()
    with pytest.raises(UserChange):
        wb._continuous_execute(cid)
    wb._continuous_execute(cid)
    assert counts()==queued
    assert wb._continuous_record(cid)['cursor']['queue']==[]
    assert wb._continuous_version(vid)['shots']==case['plan']['shots']
    with env.db() as db:
        assert db.execute('SELECT status FROM run WHERE id=?',(job['runId'],)).fetchone()[0]=='stopped'


def test_plan_changed_error_cannot_dispatch_third_request(tmp_path, monkeypatch):
    from test_continuous_wake import run_record
    from workbench.continuous import Halt

    specs = [dict(id="SEG04", order=1, sceneId="S01", duration_ms=5000, action="交接")]
    env, _, eid = make_shooting_episode(tmp_path, specs, strict_schema=False)
    wb = env.wb
    cid = run_record(env, eid, stage="plan", progressStage="plan")
    job = wb.create_task(eid, "plan", "第四段分镜")
    env.codex.script = [lambda req: dict(segments=[], shots=[]),
                        lambda req: dict(segments=[dict(id="SEG04", strategy="flex")],
                                         shots=[dict(segment="SEG04", duration_ms=1500)])]
    with pytest.raises(Halt):
        wb._continuous_execute(cid, job["runId"])
    assert len(env.codex.calls) == 2
    assert wb._continuous_record(cid)["state"] == "failed"
    assert not env.art(eid, "plan")["versions"]
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
    with pytest.raises(Halt):
        wb.resume_continuous(cid)
    assert len(env.codex.calls) == 2
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM run WHERE task_id=?", (job["taskId"],)).fetchone()[0] == 1


def test_e46_locked_speaker_order_writes_one_shot_only(tmp_path):
    from test_continuous_wake import run_record
    env=Env(tmp_path)
    case=env.full_episode(segments={'SEG04':[2000,2000,2000]},through_plan=True,deliver=False)
    wb,eid=env.wb,case['eid']
    plan=case['plan']
    shot=plan['shots'][0]
    cue=dict(speaker='MILO',text='Wait!',mode='reading',read_ms=1000)
    shot['dialogueCues']=[cue]
    vid,_=env.save_adopt(eid,'plan',plan,'freeze-wrong-speaker')
    cid=run_record(env,eid,stage='plan',progressStage='plan')
    reason='锁定台词 Wait! 应由女主人说，第一镜误写为 MILO，仅更正说话人'
    detail=dict(decision='revise',segments=['SEG04'],shotFields={shot['id']:['dialogueCues']})
    decision=wb._continuous_log(cid,'plan','expert_judgment',vid,reason,detail)
    job=wb.create_task(eid,'plan',reason,base_version_id=vid,plan_segments=['SEG04'],repair_decision=decision)
    corrected=[dict(cue,speaker='woman')]
    def answer(req):
        return draft(req,shots=json.dumps([dict(id=shot['id'],dialogueCues=corrected)]))
    env.codex.script=[answer]
    before=len(env.codex.calls),len(env.ag.calls)
    wb._continuous_execute(cid,job['runId'])
    wb._continuous_execute(cid,job['runId'])
    assert (len(env.codex.calls),len(env.ag.calls))==(before[0]+1,before[1])
    result=env.art(eid,'plan')['versions'][-1]['content']
    assert result['shots']==[dict(shot,dialogueCues=corrected),*plan['shots'][1:]]


def test_second_valid_plan_survives_failed_third_and_supplies_first_prompt(tmp_path):
    from test_continuous_wake import run_record
    from workbench.continuous import UserChange
    from workbench.db import transaction
    from workbench.executors.fake import official_segment_text
    env=Env(tmp_path)
    case=env.full_episode(segments={'SEG04':[2000,2000,2000]},through_plan=True,deliver=False)
    wb,eid=env.wb,case['eid']
    art=env.art(eid,'plan')
    base=art['adopted_version_id']
    history=[]
    for number in (1,2):
        job=wb.create_task(eid,'plan','历史稿',base_version_id=base,plan_segments=['SEG04'])
        with transaction(wb.db_path) as db:
            base=wb._new_version(db,art['id'],base,'ai',dict(case['plan'],notes=f'历史有效稿{number}'),run_id=job['runId'])
            wb._finish(job['runId'],'succeeded',db=db)
            history.append(base)
    wb.adopt(art['id'],base,art['adopted_version_id'],'freeze-second')
    cid=run_record(env,eid,stage='plan',progressStage='plan')
    reason='锁定台词错给了另一角色，修第一镜的说话人'
    fields={case['plan']['shots'][0]['id']:['dialogueCues']}
    decision=wb._continuous_log(cid,'plan','expert_judgment',base,reason,dict(decision='revise',segments=['SEG04'],shotFields=fields))
    order=dict(stage='plan',method='expert',baseVersionId=base,reason=reason,repairDecision=decision)
    third=wb.create_task(eid,'plan',reason,base_version_id=base,plan_segments=['SEG04'],repair_decision=decision)
    before=(len(env.codex.calls),len(env.ag.calls))
    env.codex.script=[lambda req:draft(req,shots='[]'),lambda req:draft(req,shots='[{"id":"wrong"}]')]
    with pytest.raises(UserChange):
        wb._continuous_execute(cid,third['runId'])
    receipt=wb.adoption_gate(base)['effectiveRelease']
    assert receipt['validVersions']==history and receipt['effectiveCount']==2
    assert receipt['failedOrder']['scope']['shotFields']==fields and receipt['diagnostic']
    assert (len(env.codex.calls),len(env.ag.calls))==(before[0]+2,before[1])
    wb._continuous_cursor(cid,nextRepair=order)
    wb._expert_repair_step(cid)
    assert not wb._continuous_record(cid)['cursor']['nextRepair']
    def first(req):
        shots=json.loads(sections(req.prompt)['plan_layout'])['shots']
        return draft(req,segments=json.dumps({'SEG04':dict(txt=official_segment_text(shots,'The dog stops.'),sound={})}))
    env.codex.script=[first]
    job=wb.create_task(eid,'prompts','正常首稿',prompt_images=False,automatic_run=cid,command_id=cid+':first-09')
    wb._continuous_cursor(cid,stage='prompts')
    wb._continuous_execute(cid,job['runId'])
    wb._continuous_execute(cid,job['runId'])
    assert len(env.art(eid,'prompts')['versions'])==1 and env.art(eid,'plan')['adopted_version_id']==base
    assert (len(env.codex.calls),len(env.ag.calls))==(before[0]+3,before[1])
