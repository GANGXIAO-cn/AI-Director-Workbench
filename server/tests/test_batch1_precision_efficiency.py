"""Batch 1 acceptance tests mapped 1-to-1 to the 9-row Batch 1 Acceptance Table.

Covers:
1. Request method deduplication & product placement on/off & same-name-different-text methods.
2. Production notes send-time dedup & 07/08/09 handoff (preserving frozen manifests).
3. Format-only repair vs content-missing repair across all 5 entrypoints + multi-batch/segment resume.
4. 08 review image fidelity (compressed JPEG, RGBA PNG, 1600x800 fine-line PNG) in single/multi-batch & local recheck.
5. Seg-03 last-shot split (75s unchanged): seg-03 only, seg-03->seg-04 joint only, no timing shift, seg-04..07 reused.
6. Duration extend 75->76s (music/publish still triggered) & earlier shift (moved ranges + later prompt reuse).
7. Same-segment shot swap & mid-segment shot insertion reference drift across all 4 binding layers.
8. Plan text unchanged image swap (scoped expert recheck + actual new image) & note-only edits (0 plan/timing churn).
9. E27-style unmarked v1 promptbasis compatibility, mixed v1+v2, missing basis, export/restore, and 0/7 counterexample.
"""
from __future__ import annotations

import copy
from io import BytesIO
import json
from pathlib import Path
import sqlite3

from PIL import Image, ImageDraw

from helpers import Env
from test_continuous_finishing import finishing_fixture
from test_document_reply import create_plan, run_row, setup_plan
from test_planwriting import make_shooting_episode
from test_revision_review import discussion
from workbench import (
    methodpack,
    planreview,
    productionnotes as pn,
    projectlibrary,
    promptbasis,
    prompts,
    referenceops,
    revisionreview,
    timeline,
)
from workbench.db import dumps, transaction
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import official_segment_text, draft, review, sections
from workbench.imageassess import assess_attachment
from workbench.service import Workbench
from workbench.storage import canonical, sha256_bytes


def _jpeg_bytes(size=(400, 300)) -> bytes:
    img = Image.linear_gradient("L").resize(size).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle((20, 20, 120, 120), outline=(220, 60, 40), width=3)
    out = BytesIO()
    img.save(out, format="JPEG", quality=82)
    return out.getvalue()


def _rgba_png_bytes(size=(32, 32)) -> bytes:
    img = Image.new("RGBA", size, (255, 40, 20, 110))
    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _fineline_png_bytes(size=(1600, 800)) -> bytes:
    img = Image.linear_gradient("L").resize(size).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.text((40, 40), "MILO / LEO DETAIL CHECK", fill="black")
    for x in range(40, 240, 4):
        draw.line((x, 100, x, 200), fill="black", width=1)
    out = BytesIO()
    img.save(out, format="PNG", compress_level=0)
    return out.getvalue()


def _plan_75s_7segs(shot_durations_by_seg=None):
    durations = shot_durations_by_seg or {
        "seg-01": [5000, 5000],
        "seg-02": [5000, 5000],
        "seg-03": [4000, 3000, 2000],
        "seg-04": [6000, 5000],
        "seg-05": [6000, 5000],
        "seg-06": [6000, 5000],
        "seg-07": [7000, 6000],
    }
    segs, shots = [], []
    global_order = 0
    for seg_order, (sid, durs) in enumerate(durations.items(), 1):
        segs.append(
            dict(
                id=sid,
                order=seg_order,
                strategy="flex",
                duration_ms=sum(durs),
                sceneId=f"S{min(seg_order, 2):02d}",
                startState=f"{sid} 起始状态",
                endState=f"{sid} 结束状态",
            )
        )
        for local_idx, dur in enumerate(durs, 1):
            global_order += 1
            shots.append(
                dict(
                    id=f"{sid}_S{local_idx:02d}",
                    segment=sid,
                    order=global_order,
                    duration_ms=dur,
                    camera="中景 固定",
                    action=f"{sid} 第{local_idx}镜动作：阿福沿柜台推进",
                    visibleRoles=[],
                    propStates={},
                    origin=dict(scene="场02", line="阿福按规章推进"),
                )
            )
    return dict(segments=segs, shots=shots, notes="75秒七段基线")


def _scoped_prompts(env, plan, image):
    doc = env.prompts_for(plan, image)
    for segment in timeline.layout(plan)["segments"]:
        doc["segments"][segment["id"]]["refs"][0]["shots"] = segment["shots"]
    return doc


def _two_shots(sid: str, action: str):
    return [
        dict(
            segment=sid, duration_ms=3000, camera="中景",
            action=f"{action}前半", attention="主角与道具", txtAnchor=f"{action}前半",
            continuity="起镜", visibleRoles=[], propStates={},
        ),
        dict(
            segment=sid, duration_ms=2000, camera="近景",
            action=f"{action}后半", attention="手部与道具", txtAnchor=f"{action}后半",
            continuity="承接前镜", visibleRoles=[], propStates={},
        ),
    ]


# ---------------------------------------------------------------------------
# Row 1: Method entry deduplication + product placement on/off + same-name diff text
# ---------------------------------------------------------------------------
def test_row1_method_dedup_product_on_off_and_same_name_diff_text(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()
    env.adopt_story(eid)
    env.prepare_stage(eid, "script")
    env.save_adopt(
        eid,
        "script",
        dict(scenes=[dict(id="场01", heading="内景", action="阿福巡店")]),
        "s-r1",
    )
    wb.set_optional_stage(eid, "stress", True, "跳过压测直接验证07输入")
    wb.open_stage(eid, "asset_design")

    skill_path = methodpack.REPO / "resources" / "skills" / "unified-film" / "SKILL.md"
    shared_text = skill_path.read_text(encoding="utf-8")
    assert shared_text.strip()

    product = dict(code="P1", name="条纹靠垫", path="p1.webp", sha256="0" * 64)
    monkeypatch.setattr(wb, "_project_resources", lambda *a: (tmp_path, dict(products=[product], sections=[])))

    with env.db() as db:
        db.execute(
            "INSERT INTO episode_product_rule VALUES(?,1) "
            "ON CONFLICT(episode_id) DO UPDATE SET minimum=1",
            (eid,),
        )

    t_on = wb.create_task(eid, "asset_design", "商品入景开启时起草", command_id="t-on")
    env.drain(t_on["runId"])
    req_on = env.codex.calls[-1]
    m_on = wb.run_manifest(t_on["runId"])["manifest"]
    skill_entries_on = [e for e in m_on["inputs"] if e["role"] == "method" and e["sha256"] == sha256_bytes(shared_text.encode("utf-8"))]
    assert len(skill_entries_on) == 1
    assert req_on.prompt.count(shared_text.strip()) == 1
    assert any(e["name"] == "asset_design.md" for e in m_on["inputs"])
    assert any(e["name"] == "product_placement.md" for e in m_on["inputs"])
    assert any(e["role"] == "project_products" for e in m_on["inputs"])

    with env.db() as db:
        db.execute("UPDATE episode_product_rule SET minimum=0 WHERE episode_id=?", (eid,))
    t_off = wb.create_task(eid, "asset_design", "关闭商品入景时起草", command_id="t-off")
    env.drain(t_off["runId"])
    req_off = env.codex.calls[-1]
    m_off = wb.run_manifest(t_off["runId"])["manifest"]
    assert not any(e["name"] == "product_placement.md" for e in m_off["inputs"])
    assert not any(e["role"] == "project_products" for e in m_off["inputs"])
    assert "项目商品目录" not in req_off.prompt

    # Same filename + different text MUST both be kept (never deduplicated by name alone).
    same_name_entries = [
        dict(role="method", name="SKILL.md", text="方法版本甲：镜头以动作连贯为主。"),
        dict(role="method", name="SKILL.md", text="方法版本乙：商品特征必须在首帧可辨。"),
        dict(role="method", name="SKILL.md", text="方法版本甲：镜头以动作连贯为主。"),
    ]
    deduped = methodpack.dedupe_method_entries(same_name_entries)
    assert len(deduped) == 2
    rendered = prompts.prompt_from(same_name_entries, "请返回完整结果", "create")
    assert "方法版本甲" in rendered and "方法版本乙" in rendered
    assert rendered.count("方法版本甲：镜头以动作连贯为主。") == 1


# ---------------------------------------------------------------------------
# Row 2: Production notes dedup & 07/08/09 handoff + internal reportVersionId linking
# ---------------------------------------------------------------------------
def test_row2_production_notes_dedup_and_07_08_09_handoff(tmp_path):
    env, pid, eid = make_shooting_episode(
        tmp_path,
        [
            dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="客厅检查"),
            dict(id="SEG02", order=2, sceneId="S01", duration_ms=5000, action="厨房取物"),
        ], initial_assets=False,
    )
    wb = env.wb
    notes = [
        dict(id="P01", note="门铃始终留在门框右侧", sceneIds=["S01"]),
        dict(id="P02", note="两段都要拍到木质托盘", sceneIds=["S01"]),
        dict(id="P03", note="第09步音画对齐时强调杯底轻响", sceneIds=["S01"]),
    ]
    report_vid, _ = env.save_adopt(
        eid,
        "stress",
        dict(retelling="复述", scope="本集", diagnosis="成立", issues=[], options=[], productionNotes=notes),
        "stress-notes",
    )

    # D1: even a legacy writer claim cannot substitute for a scoped expert handoff.
    def write_07(req):
        parsed = sections(req.prompt)
        assert "production_notes" not in parsed
        assignments = json.loads(parsed["production_note_assignments"])
        assert [n["id"] for n in assignments["notes"]] == ["P01", "P02", "P03"]
        assert "reportVersionId" not in assignments
        return draft(
            req,
            strategy="lightweight",
            assets=json.dumps([dict(id="doorbell", kind="prop", title="门铃", description="右侧门铃", imagePrompt="门铃")]),
            productionNoteResponses=json.dumps([
                dict(id="P01", owner="asset_design", status="applied", whereIds=["doorbell"], reason="资产设计落实门铃"),
                dict(id="P02", owner="plan", status="assigned", reason="08分镜跨段安排木托盘"),
                dict(id="P03", owner="prompts", status="assigned", reason="09提示词强调杯底声效"),
            ]),
        )

    env.codex.script = [write_07]
    t07 = wb.create_task(eid, "asset_design", "覆盖全部提醒并分工", command_id="t07")
    env.drain(t07["runId"])
    m07 = wb.run_manifest(t07["runId"])["manifest"]
    assert any(e["role"] == "production_notes" for e in m07["inputs"])
    assert any(e["role"] == "production_note_assignments" for e in m07["inputs"])
    v07 = env.art(eid, "asset_design")["versions"][-1]["id"]
    with env.db() as db:
        c07 = json.loads(db.execute("SELECT content FROM version WHERE id=?", (v07,)).fetchone()[0])
        assert not c07.get("productionNoteResponses")
    from test_image_assess import reply
    wb.save_episode_expert(eid,"codex")
    before = len(env.codex.calls)
    env.codex.script = [reply(dict(noteAssignments=[
        dict(id="P01", owner="asset_design", status="applied", whereIds=["doorbell"], reason="右侧门铃"),
        dict(id="P02", owner="plan", status="assigned", whereIds=[], reason="跨段安排木托盘"),
        dict(id="P03", owner="prompts", status="assigned", whereIds=[], reason="强调杯底轻响"),
    ]))]
    wb.adopt(env.art(eid, "asset_design")["id"], v07, env.art(eid, "asset_design")["adopted_version_id"], "adopt-07")
    assert len(env.codex.calls)==before+1
    with env.db() as db:
        basis=pn.context(db,eid)
        effective=basis["stages"]["asset_design"]
        assert [(r["id"],r["owner"]) for r in effective["productionNoteResponses"]]==[
            ("P01","asset_design"),("P02","plan"),("P03","prompts")]
        assert all(r["reportVersionId"]==report_vid for r in effective["productionNoteResponses"])
        assert not pn.check("asset_design",effective,basis)
        assert wb._continuous_version(v07)==c07

    # 08 plan: responds to P02 with valid cross-segment shot IDs; production_notes deduped at send time
    def write_08(req):
        parsed = sections(req.prompt)
        assert "production_notes" not in parsed
        assert [r["id"] for r in json.loads(parsed["production_note_assignments"])["notes"]]==["P02"]
        batch = json.loads(parsed["plan_batch"])
        segs_out, shots_out = [], []
        for s in batch["segments"]:
            segs_out.append(dict(id=s["id"], strategy="flex", purpose=s["action"]))
            shots_out.extend(_two_shots(s["id"], "手持木托盘"))
        return draft(
            req,
            segments=json.dumps(segs_out),
            shots=json.dumps(shots_out),
            productionNoteResponses=json.dumps([
                dict(id="P02", owner="plan", status="applied", whereIds=[batch["segmentIds"][0]+"_S01"], reason="本段有木托盘"),
            ]),
        )

    env.codex.script = [write_08,write_08]
    t08 = wb.create_task(eid, "plan", "落实跨段木托盘", command_id="t08")
    wb.execute_run(t08["runId"])
    v08 = env.art(eid, "plan")["versions"][-1]["id"]
    with env.db() as db:
        c08 = json.loads(db.execute("SELECT content FROM version WHERE id=?", (v08,)).fetchone()[0])
        assert c08["productionNoteResponses"][0]["whereIds"] == ["SEG01_S01", "SEG02_S01"]
        assert c08["productionNoteResponses"][0]["reportVersionId"] == report_vid
    wb.adopt(env.art(eid, "plan")["id"], v08, env.art(eid, "plan")["adopted_version_id"], "adopt-08")

    # 09 prompts: receives compacted assignments without reportVersionId; model omits reportVersionId and ingest restores it
    ref = env.image(pid, eid, "托盘参考")["versionId"]
    wb.mark_image(eid, ref, "required", shot_ids=["SEG01_S01", "SEG02_S01"],
                  requirement=dict(reason="两段均使用托盘参考"), command_id="required-tray")
    wb.open_stage(eid, "prompts")

    def write_09(req):
        parsed = sections(req.prompt)
        assert "production_notes" not in parsed
        assignments = json.loads(parsed["production_note_assignments"])
        assert "reportVersionId" not in assignments
        sid, = json.loads(parsed["prompt_scaffold"])
        fields = dict(segments=json.dumps({sid: dict(txt=official_segment_text(json.loads(sections(req.prompt)["plan_layout"])["shots"], "The tray moves. The cup clinks."), sound={})}))
        if sid == "SEG02":
            fields["productionNoteResponses"] = json.dumps([
                dict(id="P03", owner="prompts", status="applied", whereIds=["SEG02"], reason="提示词已标注杯底轻响"),
            ])
        return draft(req, **fields)

    env.codex.script = [write_09, write_09]
    t09 = wb.create_task(eid, "prompts", "落实09声效提醒", rebuild=True, prompt_images=False, command_id="t09")
    wb.execute_run(t09["runId"])
    assert run_row(env,t09["runId"])["status"] == "succeeded", run_row(env,t09["runId"])["diagnostic"]
    v09 = env.art(eid, "prompts")["versions"][-1]["id"]
    with env.db() as db:
        c09 = json.loads(db.execute("SELECT content FROM version WHERE id=?", (v09,)).fetchone()[0])
        assert c09["productionNoteResponses"][0]["reportVersionId"] == report_vid
        assert not pn.check("prompts", c09, pn.context(db, eid), coverage=True)


# ---------------------------------------------------------------------------
# Row 3: Format-only repair vs content-missing/truncated repair across all 5 entrypoints
# ---------------------------------------------------------------------------
def test_row3_format_only_vs_content_missing_all_entrypoints(tmp_path):
    # 1) service.execute_run: review complete reply (wrong runId) vs missing observations (same error text / bad shape)
    env = Env(tmp_path)
    ep = env.full_episode(segments={f"G{i:02}": [8000] for i in range(1,5)}, through_plan=True)
    wb = env.wb
    pvid, _ = env.save_adopt(ep["eid"], "prompts", env.prompts_for(ep["plan"], ep["img"]["versionId"]))

    def exercise(env, task, handlers):
        rid = task["runId"]
        executor = env.wb.executors[run_row(env, rid)["provider"]]
        executor.script = list(handlers)
        before = len(executor.calls)
        env.wb.execute_run(rid)
        if handlers[-1].__name__ in ("rev_wrong_id", "pr_bad_env", "sw_s2_bad_base"):
            sent = executor.calls[before:]
            assert sent and all(req.attempt == 1 for req in sent)
            assert not any("完整修正版" in req.prompt for req in sent)
            assert run_row(env, rid)["format_attempts"] == 0
        result = run_row(env, rid)
        assert result["status"] == "succeeded", result["diagnostic"]
        assert not executor.script, "Injected failure or recovery never ran"

    def invalid_envelope(req, value):
        path = req.workdir.parent / f"raw-response-{req.attempt}.txt"
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return ExecOutcome(False, error_class="schema", diagnostic="invalid outer envelope")

    def rev_wrong_id(req):
        assert len(req.images) == 1
        value = review(req, "pass")
        value["runId"] = "wrong-run"
        return invalid_envelope(req, value)

    def rev_missing_obs(req):
        value = review(req, "pass")
        value["observations"] = []
        return invalid_envelope(req, value)

    def rev_missing_decision(req):
        value = review(req, "pass")
        value.pop("decision")
        return invalid_envelope(req, value)

    def rev_conflicting_replies(req):
        first = json.dumps(review(req, "pass"))
        second = json.dumps(review(req, "return", [dict(reason="画面不清楚")]))
        path = req.workdir.parent / f"raw-response-{req.attempt}.txt"
        path.write_text(f"```json\n{first}\n```\n```json\n{second}\n```", encoding="utf-8")
        return ExecOutcome(False, error_class="schema", diagnostic="invalid outer envelope")

    def rev_full_fallback(req):
        assert req.attempt == 2 and len(req.images) == 1
        assert "只把上一轮完整回包" not in req.prompt
        return review(req, "pass")

    for number, (label, handlers) in enumerate([("ok", [rev_wrong_id]),
                             ("missing", [rev_missing_obs, rev_full_fallback]),
                             ("undecided", [rev_missing_decision, rev_full_fallback]),
                             ("conflicting", [rev_conflicting_replies, rev_full_fallback])],1):
        task = wb.start_prompt_review(pvid, f"G{number:02}", "cold_read", "row3-rev-" + label)
        exercise(env, task, handlers)

    # 2) retry_run :format-switch: strips images & background when formatRepairOnly=True, preserves manifest["inputs"]
    env2, eid2 = setup_plan(tmp_path / "sw")
    wb2 = env2.wb
    content2 = dict(env2.plan86(), notes="保留全部镜头")
    task_sw = create_plan(env2, eid2)
    rid1 = task_sw["runId"]
    # Simulate a failed run whose raw-response-1.txt holds complete reply with only an envelope error
    env2.ag.script = [
        lambda req: dict(kind="draft", fields=dict(content2, badField="x")),
        lambda req: dict(kind="draft", fields=dict(content2, badField="y")),
    ]
    wb2.execute_run(rid1)
    assert run_row(env2, rid1)["status"] == "failed"
    retry_res = wb2.retry_run(rid1, provider="antigravity", command_id=f"c:format-switch:0:{rid1}")
    rid2 = retry_res["runId"]
    m2 = wb2.run_manifest(rid2)["manifest"]
    assert m2.get("formatRepairOnly") is True and len(m2["inputs"]) > 0
    seen_retry = []
    def retry_exec(req):
        seen_retry.append(req)
        return dict(kind="draft", fields=content2)
    env2.ag.script = [retry_exec]
    wb2.execute_run(rid2)
    assert run_row(env2, rid2)["status"] == "succeeded"
    assert seen_retry[0].images == [] and "完整修正版" in seen_retry[0].prompt
    assert "夜班柴犬" not in seen_retry[0].prompt

    # 3) service.execute_run truncated JSON keeps full context + binary image
    env3 = Env(tmp_path / "trunc")
    ep3 = env3.full_episode(segments={"G01": [8000]}, through_plan=True)
    ep3["prompts"], _ = env3.save_adopt(ep3["eid"], "prompts", env3.prompts_for(ep3["plan"], ep3["img"]["versionId"]))
    def trunc_first(req):
        (req.workdir.parent / "raw-response-1.txt").write_text('{"schemaVersion":1,"observations":', encoding="utf-8")
        return ExecOutcome(False, error_class="schema", diagnostic="Expecting value")
    rv_tr = env3.wb.start_prompt_review(ep3["prompts"], "G01", "cold_read", "trunc-rv")
    exercise(env3, rv_tr, [trunc_first, rev_full_fallback])

    # 4) planreview + planwriting + segmentwriting formatOnly + batch resume
    env4, pid4, eid4 = make_shooting_episode(
        tmp_path / "batched",
        [
            dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="第一段动作"),
            dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="第二段动作"),
        ],
    )
    wb4 = env4.wb
    # planwriting: batch 1 succeeds; batch 2 fails twice with complete reply (envelope kind='discussion'); retry resumes only batch 2 formatOnly
    def pw_b1(req):
        return draft(
            req,
            segments=json.dumps([dict(id="SEG01", strategy="flex", purpose="第一段")]),
            shots=json.dumps(_two_shots("SEG01", "第一段动作")),
        )
    def pw_b2_bad_envelope(req):
        out = draft(
            req,
            segments=json.dumps([dict(id="SEG02", strategy="flex", purpose="第二段")]),
            shots=json.dumps(_two_shots("SEG02", "第二段动作")),
        )
        out["kind"] = "discussion"
        return out
    env4.codex.script = [pw_b1, pw_b2_bad_envelope, pw_b2_bad_envelope]
    pw_task = wb4.create_task(eid4, "plan", "分批08写稿", command_id="pw-r3")
    wb4.execute_run(pw_task["runId"])
    assert run_row(env4, pw_task["runId"])["status"] == "failed"
    receipt_pw = json.loads((wb4.store.run_dir(pw_task["runId"]) / "segment-repair.json").read_text())
    assert receipt_pw["segment"] == "SEG02" and receipt_pw["formatOnly"] is True

    pw_retry = wb4.retry_run(pw_task["runId"], command_id="pw-r3-retry")
    pw_retry_reqs = []
    def pw_b2_fixed(req):
        pw_retry_reqs.append(req)
        assert "完整修正版" in req.prompt
        return draft(
            req,
            segments=json.dumps([dict(id="SEG02", strategy="flex", purpose="第二段")]),
            shots=json.dumps(_two_shots("SEG02", "第二段动作")),
        )
    env4.codex.script = [pw_b2_fixed]
    wb4.execute_run(pw_retry["runId"])
    assert run_row(env4, pw_retry["runId"])["status"] == "succeeded"
    assert len(pw_retry_reqs) == 1  # batch 1 skipped on resume!

    plan_vid = env4.art(eid4, "plan")["versions"][-1]["id"]
    ref_img = env4.image(pid4, eid4, "参照", rgb=(40, 50, 60))["versionId"]
    wb4.mark_image(eid4, ref_img, "required", shot_ids=["SEG01_S01"], requirement=dict(reason="参照"))

    # planreview: complete fenced review -> local validation; missing observations -> keeps images!
    def pr_bad_env(req):
        assert len(req.images) == 1
        raw = json.dumps(review(req, "pass"), ensure_ascii=False)
        (req.workdir.parent / "raw-response-1.txt").write_text("```json\n" + raw + "\n```")
        return ExecOutcome(False, error_class="schema", diagnostic="invalid outer envelope")
    prv = wb4.submit_review(plan_vid, "pr-r3")
    exercise(env4, prv, [pr_bad_env])

    # Negative check on planreview: missing observations retains real images on retry
    env4_neg, pid4n, eid4n = make_shooting_episode(tmp_path / "pr_miss", [dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="动作")])
    env4_neg.codex.script = [lambda r: draft(r, segments=json.dumps([dict(id="SEG01", strategy="flex", purpose="x")]), shots=json.dumps(_two_shots("SEG01", "动作")))]
    env4_neg.wb.execute_run(env4_neg.wb.create_task(eid4n, "plan", "起草")["runId"])
    pvid_n = env4_neg.art(eid4n, "plan")["versions"][-1]["id"]
    img_n = env4_neg.image(pid4n, eid4n, "细节图", rgb=(80, 90, 100))["versionId"]
    env4_neg.wb.mark_image(eid4n, img_n, "required", shot_ids=["SEG01_S01"], requirement=dict(reason="看图"))
    prv_missing = env4_neg.wb.submit_review(pvid_n, "pr-miss")
    exercise(env4_neg, prv_missing, [rev_missing_obs, rev_full_fallback])

    # segmentwriting: complete reply with wrong baseVersionId -> local binding; missing txt -> loads image!
    wb4.adopt(env4.art(eid4, "plan")["id"], plan_vid, None, "adopt-p4")
    wb4.open_stage(eid4, "prompts")
    base_pr = env4.prompts_for(json.loads(wb4.store.read_blob(env4.art(eid4, "plan")["versions"][-1]["blob_hash"])), ref_img)
    base_pr_vid = wb4.save_manual(env4.art(eid4, "prompts")["id"], None, base_pr, "bp4")["versionId"]

    def sw_s1_ok(req):
        return draft(req, segments=json.dumps(dict(SEG01=dict(txt=official_segment_text(json.loads(sections(req.prompt)["plan_layout"])["shots"], "Afu enters."), sound={}))))
    returned = {}
    def sw_s2_bad_base(req):
        returned["SEG02"] = dict(txt=official_segment_text(json.loads(sections(req.prompt)["plan_layout"])["shots"], "Afu holds tray."), sound={})
        out = draft(req, segments=json.dumps(returned))
        out["baseVersionId"] = "wrong-base"
        return invalid_envelope(req, out)
    t_sw = wb4.create_task(eid4, "prompts", "逐段重写", base_version_id=base_pr_vid, prompt_segments=["SEG01","SEG02"], prompt_images=True, command_id="t-sw")
    exercise(env4, t_sw, [sw_s1_ok, sw_s2_bad_base])


# ---------------------------------------------------------------------------
# Row 4: 08 single/multi-batch review & local 返修独审复看 keep full-res JPEG / RGBA / fine-line PNG
# ---------------------------------------------------------------------------
def test_row4_08_review_and_local_recheck_image_fidelity(tmp_path, monkeypatch):
    jpeg_raw = _jpeg_bytes()
    rgba_raw = _rgba_png_bytes()
    fineline_raw = _fineline_png_bytes()

    assert assess_attachment("j.jpg", jpeg_raw, preserve_detail=True)["data"] == jpeg_raw
    rgba_sent = assess_attachment("a.png", rgba_raw, preserve_detail=True)
    assert rgba_sent["data"] == rgba_raw
    with Image.open(BytesIO(rgba_sent["data"])) as im:
        assert im.mode == "RGBA" and im.getpixel((0, 0))[3] == 110
    fine_sent = assess_attachment("f.png", fineline_raw, preserve_detail=True)
    assert fine_sent["name"].endswith(".jpg") and len(fine_sent["data"]) < len(fineline_raw) / 3
    with Image.open(BytesIO(fine_sent["data"])) as im:
        assert im.size == (1600, 800)
        gray = im.convert("L")
        assert all(gray.getpixel((x, 150)) + 20 < gray.getpixel((x + 2, 150)) for x in range(40, 240, 4))

    # Multi-batch 08 review + batch-1 resume + all 3 image types
    env, pid, eid = make_shooting_episode(
        tmp_path,
        [
            dict(id="SEG01", order=1, sceneId="S01", duration_ms=5000, action="场景1动作"),
            dict(id="SEG02", order=2, sceneId="S02", duration_ms=5000, action="场景2动作"),
        ],
    )
    wb = env.wb
    def pw(req):
        batch = json.loads(sections(req.prompt)["plan_batch"])
        s = batch["segments"][0]
        return draft(
            req,
            segments=json.dumps([dict(id=s["id"], strategy="flex", purpose=s["action"])]),
            shots=json.dumps(_two_shots(s["id"], s["action"])),
        )
    env.codex.script = [pw, pw]
    wb.execute_run(wb.create_task(eid, "plan", "两批分镜")["runId"])
    plan_vid = env.art(eid, "plan")["versions"][-1]["id"]

    vid_jpeg = wb.register_asset(pid, "JPEG参考", jpeg_raw, "scene", episode_id=eid)["versionId"]
    vid_rgba = wb.register_asset(pid, "透明PNG参考", rgba_raw, "prop", episode_id=eid)["versionId"]
    vid_fine = wb.register_asset(pid, "细线PNG参考", fineline_raw, "scene", episode_id=eid)["versionId"]
    wb.mark_image(eid, vid_jpeg, "required", shot_ids=["SEG01_S01"], requirement=dict(reason="J"))
    wb.mark_image(eid, vid_rgba, "required", shot_ids=["SEG02_S01"], requirement=dict(reason="R"))
    wb.mark_image(eid, vid_fine, "required", shot_ids=["SEG02_S01"], requirement=dict(reason="F"))

    def single_review(req):
        sid, = json.loads(sections(req.prompt)['reviewed_version'])['reviewedSegments']
        originals = {vid_jpeg: jpeg_raw} if sid=='SEG01' else {vid_rgba: rgba_raw, vid_fine: fine_sent['data']}
        assert len(req.images)==len(originals)
        for vid, raw in originals.items():
            image = next(p for p in req.images if vid in p.name)
            assert image.name in req.prompt and image.read_bytes()==raw
        return review(req, "pass")

    single = wb.submit_review(plan_vid, "single-rv")["runId"]
    executor = wb.executors[run_row(env, single)["provider"]]
    executor.script = [single_review]*2
    wb.execute_run(single)
    assert run_row(env, single)["status"] == "succeeded"
    assert not executor.script

    def batch_opinion(sid):
        return dict(decision="pass", observations=[dict(objectId=sid, unit="segment", anchor=sid, evidence="可见参考图细节")], issues=[])

    def rv_b1(req):
        names = [p.name for p in req.images]
        assert any(vid_jpeg in n for n in names) and any(n in req.prompt for n in names)
        return batch_opinion("SEG01")
    def rv_b2_fail(req):
        names = [p.name for p in req.images]
        assert any(vid_rgba in n for n in names) and any(vid_fine in n and n.endswith(".jpg") for n in names)
        fine_p = next(p for p in req.images if vid_fine in p.name)
        rgba_p = next(p for p in req.images if vid_rgba in p.name)
        with Image.open(fine_p) as im:
            assert im.size == (1600, 800)
        with Image.open(rgba_p) as im:
            assert im.mode == "RGBA"
        return ExecOutcome(False, error_class="schema", diagnostic="bad")
    env.codex.script = [rv_b1, rv_b2_fail, rv_b2_fail]
    assert wb.submit_review(plan_vid, "single-again")["runId"] == single
    with env.db() as db:
        art = env.art(eid, "plan")
        initial = next(v["content"] for v in art["versions"] if v["id"] == plan_vid)
        batch_version = wb._new_version(db, art["id"], None, "manual", dict(initial,notes="新版核对参考图细节"))
    prv = wb.submit_review(batch_version, "multi-rv")
    wb.execute_run(prv["runId"])
    assert run_row(env, prv["runId"])["status"] == "failed"

    # Frozen manifest keeps original lossless blobs intact
    m_prv = wb.run_manifest(prv["runId"])["manifest"]
    fine_entry = next(e for e in m_prv["inputs"] if vid_fine in e["name"] and e.get("binary"))
    assert fine_entry["name"].endswith(".png") and wb.store.read_blob(fine_entry["sha256"]) == fineline_raw

    # Retry skips completed batch 1 and delivers full-res image to batch 2!
    b2_calls = []
    def rv_b2_retry(req):
        b2_calls.append(req)
        assert any(vid_fine in p.name and p.suffix == ".jpg" for p in req.images)
        return batch_opinion("SEG02")
    env.codex.script = [rv_b2_retry]
    prv2 = wb.retry_run(prv["runId"], command_id="multi-rv-retry")
    wb.execute_run(prv2["runId"])
    assert run_row(env, prv2["runId"])["status"] == "succeeded" and len(b2_calls) == 1

    # Local bounded_judgment (返修独审复看) on stage='plan' also preserves full-res JPEG transport & original blob
    local_task = wb.create_task(
        eid, "plan", "复看细线", discussion_only=True, workspace_revision=env.art(eid,"plan")["revision"],
        bounded_judgment=dict(kind="返修独审复看", instructions="核对细节", materials=dict(imageIds=[vid_fine])),
        creation_role="review",
    )
    seen_local = []
    def local_rv(req):
        seen_local.append(req)
        fine_p = next(p for p in req.images if vid_fine in p.name)
        assert fine_p.suffix == ".jpg" and fine_p.name in req.prompt
        with Image.open(fine_p) as im:
            assert im.size == (1600, 800)
        return discussion(req, opinion="细线可辨。")
    wb.executors[run_row(env,local_task["runId"])["provider"]].script = [local_rv]
    wb.execute_run(local_task["runId"])
    assert run_row(env, local_task["runId"])["status"] == "succeeded"
    assert len(seen_local) == 1


# ---------------------------------------------------------------------------
# Row 5: Seg-03 last shot 2s -> two 1s windows (75s unchanged)
# ---------------------------------------------------------------------------
def test_row5_seg03_last_shot_split_75s_unchanged(tmp_path):
    env = Env(tmp_path)
    pid, eid = env.new_episode(spec_overrides=dict(targetDuration="over_60"))
    env.adopt_story(eid)
    env.script(eid)
    old_plan = _plan_75s_7segs()
    wb = env.wb
    p_v1, _ = env.save_adopt(eid, "plan", old_plan, "p75-v1")
    img = env.image(pid, eid)["versionId"]
    pr_v1, _ = env.save_adopt(eid, "prompts", _scoped_prompts(env, old_plan, img), "pr75-v1")

    new_plan = copy.deepcopy(old_plan)
    seg3_shots = [s for s in new_plan["shots"] if s["segment"] == "seg-03"]
    last = seg3_shots[-1]
    assert last["duration_ms"] == 2000
    idx = new_plan["shots"].index(last)
    split_a = dict(last, id="seg-03_S03", duration_ms=1000, action="动作前段：停在门前")
    split_b = dict(last, id="seg-03_S04", order=last["order"] + 1, duration_ms=1000, action="动作后段：抬爪叩门")
    for later in new_plan["shots"][idx + 1:]:
        later["order"] += 1
    new_plan["shots"] = new_plan["shots"][:idx] + [split_a, split_b] + new_plan["shots"][idx + 1:]

    p_v2 = wb.save_manual(env.art(eid, "plan")["id"], p_v1, new_plan, "split-seg03-last")["versionId"]
    pre = wb.plan_preview(p_v2)
    assert pre["totalBefore"] == pre["totalAfter"] == 75000
    assert pre["changedSegments"] == ["seg-03"]
    assert pre["joints"] == [["seg-03", "seg-04"]]
    assert pre["shifted"] == []
    assert [d["target"] for d in pre["downstream"]] == ["提示词 seg-03", "关键帧 seg-03"]

    wb.adopt(env.art(eid, "plan")["id"], p_v2, p_v1, "adopt-split")
    with env.db() as db:
        pending = {r["target_ref"] for r in wb.impacts(eid)}
        assert pending == {"prompts:seg-03", "joint:seg-03-seg-04"}
        match = promptbasis.match_segments(db, eid, pr_v1, new_plan)
    assert match["matched"] == ["seg-01", "seg-02", "seg-04", "seg-05", "seg-06", "seg-07"]
    assert match["changed"] == ["seg-03"]


# ---------------------------------------------------------------------------
# Row 6: Last shot +1s (75->76s) & earlier seg +1s (shifted + unchanged reuse)
# ---------------------------------------------------------------------------
def test_row6_duration_extend_75_to_76_and_earlier_shift_reuse(tmp_path):
    env = Env(tmp_path)
    pid, eid = env.new_episode(spec_overrides=dict(targetDuration="over_60"))
    env.adopt_story(eid)
    env.script(eid)
    old_plan = _plan_75s_7segs()
    wb = env.wb
    p_v1, _ = env.save_adopt(eid, "plan", old_plan, "p75")
    img = env.image(pid, eid)["versionId"]
    pr_v1, _ = env.save_adopt(eid, "prompts", _scoped_prompts(env, old_plan, img), "pr75")

    # Case A: extend final segment's last shot 75s -> 76s
    ext_last = copy.deepcopy(old_plan)
    ext_last["shots"][-1]["duration_ms"] += 1000
    ext_last["segments"][-1]["duration_ms"] += 1000
    v_last = wb.save_manual(env.art(eid, "plan")["id"], p_v1, ext_last, "ext-last")["versionId"]
    pre_last = wb.plan_preview(v_last)
    assert pre_last["shifted"] == []
    assert (pre_last["totalBefore"], pre_last["totalAfter"]) == (75000, 76000)
    targets = [d["target"] for d in pre_last["downstream"]]
    assert "声音与音乐对位表" in targets and "发布包对位时间" in targets

    # Case B: extend seg-02 by +1s -> seg-03..07 shift start_ms, unchanged later prompts stay matched & reusable
    ext_early = copy.deepcopy(old_plan)
    ext_early["segments"][1]["duration_ms"] += 1000
    for s in ext_early["shots"]:
        if s["id"] == "seg-02_S02":
            s["duration_ms"] += 1000
    v_early = wb.save_manual(env.art(eid, "plan")["id"], p_v1, ext_early, "ext-early")["versionId"]
    pre_early = wb.plan_preview(v_early)
    assert [(x["segment"], x["startAfter"] - x["startBefore"]) for x in pre_early["shifted"]] == [
        ("seg-03", 1000), ("seg-04", 1000), ("seg-05", 1000), ("seg-06", 1000), ("seg-07", 1000)
    ]
    assert pre_early["changedSegments"] == ["seg-02"]
    wb.adopt(env.art(eid, "plan")["id"], v_early, p_v1, "adopt-early")
    with env.db() as db:
        m_early = promptbasis.match_segments(db, eid, pr_v1, ext_early)
    assert m_early["matched"] == ["seg-01", "seg-03", "seg-04", "seg-05", "seg-06", "seg-07"]
    assert m_early["changed"] == ["seg-02"]


# ---------------------------------------------------------------------------
# Row 7: Swap two shots in same segment & mid-segment insertion drift detection
# ---------------------------------------------------------------------------
def test_row7_swap_shots_and_mid_segment_insertion_reference_drifts(tmp_path, monkeypatch):
    env = Env(tmp_path)
    pid, eid = env.new_episode(spec_overrides=dict(targetDuration="over_60"))
    env.adopt_story(eid)
    env.script(eid)
    wb = env.wb

    # Product placement catalog setup
    prod_img = _rgba_png_bytes((24, 24))
    prod_path = tmp_path / "cushion.png"
    prod_path.write_bytes(prod_img)
    product = dict(code="P15", name="条纹靠垫", path=prod_path.name, sha256=sha256_bytes(prod_img))
    monkeypatch.setattr(wb, "_project_resources", lambda *a: (tmp_path, dict(products=[product], sections=[])))
    with env.db() as db:
        db.execute("INSERT INTO episode_product_rule VALUES(?,1) ON CONFLICT(episode_id) DO UPDATE SET minimum=1", (eid,))
    wb.use_project_product(eid, "P15", "use-p15")

    ref_scene = env.image(pid, eid, name="靠垫客厅场景", category="scene", rgb=(90, 80, 70))["versionId"]
    grid_img = env.image(pid, eid, name="seg-03 九宫格", category="grid", grid=True, rgb=(30, 40, 50))["versionId"]

    base_plan = _plan_75s_7segs()
    # Add cross-shot refs & startAssetId & grid cells on seg-03 BEFORE swapping/inserting
    seg3 = next(s for s in base_plan["segments"] if s["id"] == "seg-03")
    seg3["cells"] = [dict(cell=1, shotId="seg-03_S02", visual="靠垫放在沙发左侧"), *[dict(cell=i, shotId="seg-03_S03", visual=f"第{i}格") for i in range(2, 10)]]
    s3_1 = next(s for s in base_plan["shots"] if s["id"] == "seg-03_S01")
    s3_2 = next(s for s in base_plan["shots"] if s["id"] == "seg-03_S02")
    s3_3 = next(s for s in base_plan["shots"] if s["id"] == "seg-03_S03")
    s3_1["dialogueCues"] = [dict(speaker="afu", text="Woof!", direction="轻", offset_ms=0, pause_ms=0, mode="words", rate=120, throughShot="seg-03_S02")]
    s3_2["action"] = "阿福把条纹靠垫按在沙发左角"
    s3_2["startAssetId"] = ref_scene

    # First check same-duration swap inside seg-03
    swapped = copy.deepcopy(base_plan)
    a_idx = next(i for i, s in enumerate(swapped["shots"]) if s["id"] == "seg-03_S01")
    b_idx = next(i for i, s in enumerate(swapped["shots"]) if s["id"] == "seg-03_S02")
    swapped["shots"][a_idx]["order"], swapped["shots"][b_idx]["order"] = swapped["shots"][b_idx]["order"], swapped["shots"][a_idx]["order"]
    pre_swap = timeline.preview(base_plan, swapped)
    assert pre_swap["totalBefore"] == pre_swap["totalAfter"]
    assert pre_swap["changedSegments"] == ["seg-03"]

    # Adopt base_plan and record bindings against seg-03_S02 (whose action moves to seg-03_S03 after mid-segment insert)
    p_v1, _ = env.save_adopt(eid, "plan", base_plan, "p-v1")
    wb.save_product_placement(eid, "P15", "seg-03_S02", "沙发左角靠垫", ref_scene, "靠垫可见", "pp-v1")
    with env.db() as db:
        stored = db.execute("SELECT shot_hash FROM product_placement WHERE episode_id=?", (eid,)).fetchone()[0]
        legacy = sha256_bytes(canonical(s3_2))
        shifted = dict(s3_2, order=s3_2["order"] + 1)
        for digest in (stored, legacy):
            assert projectlibrary.shot_hash_matches(db, eid, shifted, digest, {})
            assert not projectlibrary.shot_hash_matches(db, eid, dict(shifted, action="换一个动作"), digest, {})
        assert not projectlibrary.shot_hash_matches(db, eid, shifted, None, {})

    wb.mark_image(eid, ref_scene, "required", shot_ids=["seg-03_S02"], requirement=dict(reason="靠垫入景"), command_id="mk-ref")
    wb.set_grid_cell(eid, grid_img, 1, 0, p_v1, "seg-03_S02", 0, "grid-c1")

    prompts_doc = _scoped_prompts(env, base_plan, ref_scene)
    prompts_doc["segments"]["seg-03"]["refs"] = [
        dict(assetVersionId=ref_scene, label="图片1", kind="image", role="靠垫场景", shots=["seg-03_S02"]),
        dict(assetVersionId=grid_img, label="图片2", kind="image", role="九宫格", shots=["seg-03_S02"]),
    ]
    prompts_doc["segments"]["seg-03"]["txt"] = "00:00.000-00:09.000 图片1 图片2 Woof! 阿福按住靠垫。"
    pv1, _ = env.save_adopt(eid, "prompts", prompts_doc, "pr-v1")
    env.review_segments(pv1, [s["id"] for s in base_plan["segments"]], cid="rv1")
    env.save_adopt(eid, "publish", dict(title="Cozy Couch", body="Afu places the cushion.", tags=["dog"], suno_title="Cozy", suno_style="lofi", suno_exclude="vocals"), "pub1")

    # Insert a new shot at seg-03_S02 (right before cushion shot) -> old seg-03_S02 cushion action shifts to seg-03_S03 while seg-03_S02 still exists!
    inserted = copy.deepcopy(base_plan)
    ins_idx = next(i for i, s in enumerate(inserted["shots"]) if s["id"] == "seg-03_S02")
    new_mid = dict(
        id="seg-03_S02", segment="seg-03", order=s3_2["order"], duration_ms=1000,
        camera="全景", action="门厅空镜过渡（尚无靠垫）", visibleRoles=[], propStates={},
        startAssetId=ref_scene, origin=s3_2["origin"],
    )
    shifted_old_s2 = dict(s3_2, id="seg-03_S03", order=s3_2["order"] + 1, duration_ms=2000)
    shifted_old_s2.pop("startAssetId", None)
    shifted_old_s3 = dict(s3_3, id="seg-03_S04", order=s3_2["order"] + 2)
    tail_start = ins_idx + 2
    tail = [dict(s, order=s["order"] + 1) for s in inserted["shots"][tail_start:]]
    inserted["shots"] = inserted["shots"][:ins_idx] + [new_mid, shifted_old_s2, shifted_old_s3] + tail

    p_v2 = wb.save_manual(env.art(eid, "plan")["id"], p_v1, inserted, "insert-mid-seg03")["versionId"]
    pre_ins = wb.plan_preview(p_v2)
    drift_kinds = {d["kind"] for d in pre_ins["referenceDrifts"]}
    assert {"image_choice", "grid_cell_binding", "product_placement", "dialogue_cue_ref", "plan_grid_cell", "shot_frame_asset"} <= drift_kinds
    assert any(d.get("movedToShotId") == "seg-03_S03" for d in pre_ins["referenceDrifts"])
    ambiguous = copy.deepcopy(inserted)
    next(s for s in ambiguous["shots"] if s["id"] == "seg-03_S04")["action"] = s3_2["action"]
    with env.db() as db:
        ambiguous_drifts = referenceops.plan_reference_drifts(db, eid, base_plan, ambiguous, old_plan_id=p_v1)
    affected = [d for d in ambiguous_drifts if d.get("oldAction") == s3_2["action"]]
    assert {"image_choice", "dialogue_cue_ref", "product_placement"} <= {d["kind"] for d in affected}
    assert all(d.get("movedToShotId") is None for d in affected)

    ap_ins = wb.adoption_preview(p_v2)
    assert any("引用核对" in it["target"] for it in ap_ins["items"])

    first_review = wb.submit_review(p_v1, "first-review-drift")
    env.drain(first_review["runId"])
    with env.db() as db:
        rev_payload, _ = revisionreview.plan_changes(wb, db, eid, base_plan, inserted, ["seg-03"], first_review["runId"], None)
        assert rev_payload.get("referenceDrifts")

    # Candidate review records drift; delivery inherits the accepted existing shot.
    wb.adopt(env.art(eid, "plan")["id"], p_v2, p_v1, "adopt-inserted")
    assert wb.product_placements(eid)["records"][0]["issue"] == "关联镜头已变动，须复核入景位置"
    problems, _ = wb.delivery_problems(eid, "trial", ["seg-03"])
    prob_kinds = {p.get("kind") for p in problems}
    assert not {"binding_drift", "grid_binding_drift"} & prob_kinds

    # Rebind all drifted references to seg-03_S03 and update intra-plan refs + prompts + publish
    rebound = copy.deepcopy(inserted)
    r_seg3 = next(s for s in rebound["segments"] if s["id"] == "seg-03")
    r_seg3["cells"][0]["shotId"] = "seg-03_S03"
    r_s1 = next(s for s in rebound["shots"] if s["id"] == "seg-03_S01")
    r_s1["dialogueCues"][0]["throughShot"] = "seg-03_S03"
    r_s2 = next(s for s in rebound["shots"] if s["id"] == "seg-03_S02")
    r_s2.pop("startAssetId", None)
    r_s3 = next(s for s in rebound["shots"] if s["id"] == "seg-03_S03")
    r_s3["startAssetId"] = ref_scene
    p_v3, _ = env.save_adopt(eid, "plan", rebound, "p-v3")
    wb.save_product_placement(eid, "P15", "seg-03_S03", "沙发左角靠垫", ref_scene, "靠垫可见", "pp-v3")
    wb.mark_image(eid, ref_scene, "required", shot_ids=["seg-03_S03"], requirement=dict(reason="靠垫入景"), command_id="mk-ref3")
    wb.set_grid_cell(eid, grid_img, 1, 1, p_v3, "seg-03_S03", 0, "grid-c1-v3")
    prompts_v3 = copy.deepcopy(prompts_doc)
    prompts_v3["segments"]["seg-03"]["refs"] = [
        dict(assetVersionId=ref_scene, label="图片1", kind="image", role="靠垫场景", shots=["seg-03_S03"]),
        dict(assetVersionId=grid_img, label="图片2", kind="image", role="九宫格", shots=["seg-03_S03"]),
    ]
    pv3, _ = env.save_adopt(eid, "prompts", prompts_v3, "pr-v3")
    env.review_segments(pv3, [s["id"] for s in rebound["segments"]], cid="rv3")
    env.save_adopt(eid, "publish", dict(title="Cozy Couch", body="Afu places the cushion.", tags=["dog"], suno_title="Cozy", suno_style="lofi", suno_exclude="vocals"), "pub3")
    delivery = wb.deliver(eid, "full", "deliver-rebound")
    assert wb.verify_delivery(delivery["deliveryId"])["ok"]
    package = json.loads((Path(delivery["path"]) / "episode.json").read_bytes())
    segment = next(seg for seg in package["segments"] if seg["id"] == "seg-03")
    assert {ref["asset_id"]: ref["shots"] for ref in segment["references"]} == {
        ref_scene: ["seg-03_S03"], grid_img: ["seg-03_S03"],
    }


# ---------------------------------------------------------------------------
# Row 8: Unchanged plan text + swap image binding / note-only edits
# ---------------------------------------------------------------------------
def test_row8_image_swap_and_note_only_edits(tmp_path):
    env, case, cid, _ = finishing_fixture(tmp_path, scoped=True)
    wb, eid = env.wb, case["eid"]
    plan_art = env.art(eid, "plan")
    pvid = plan_art["adopted_version_id"]
    plan = wb._continuous_version(pvid)
    old_img = case["img"]["versionId"]
    new_img = env.image(case["pid"], eid, name="新场景参考", category="scene", rgb=(88, 99, 111))["versionId"]

    wb.bind_required_image(eid, old_img, ["S01", "S02", "S03"], pvid, "worksheet", "b1", "原绑定", None)
    env.drain(wb.submit_review(pvid, "row8-first-rv")["runId"])
    gate = wb.adoption_gate(pvid)
    op = dict(action="replace", shots=["S01"], purpose="换新场景图", reason="S01改用新参考", **{"from": old_img, "to": new_img})
    oid = wb._continuous_log(
        cid, "plan", "expert_judgment", pvid, "只换S01参考图",
        dict(
            decision="revise",
            referenceOps=[op],
            referenceBasis={s["id"]: referenceops.shot_basis(s) for s in plan["shots"]},
            manuscriptChange=False,
            segments=["G01"],
            review=gate["review"],
        ),
    )
    referenceops.apply(wb, cid, pvid, oid)
    rev_payload, rev_rec = revisionreview.prepare(wb, cid, "plan", pvid)
    assert rev_rec["checked"] == ["G01"] and rev_rec["inherited"] == ["G02"]
    assert new_img in rev_payload["imageIds"]
    assert rev_payload["manuscriptChanged"] == []

    # Pure note / productionNoteResponses edit on plan: zero segment/joint/timing impact!
    note_only_plan = copy.deepcopy(plan)
    note_only_plan["notes"] = "只补一条导演说明，不改镜号与时长"
    note_only_plan["productionNoteResponses"] = [dict(id="P01", owner="plan", status="applied", whereIds=["S01"], reason="仅纠正说明")]
    v_note = wb.save_manual(plan_art["id"], pvid, note_only_plan, "note-only-plan")["versionId"]
    pre = wb.plan_preview(v_note)
    assert pre["changedSegments"] == [] and pre["joints"] == [] and pre["shifted"] == [] and pre["downstream"] == []
    before_impacts = wb.impacts(eid)
    wb.adopt(plan_art["id"], v_note, pvid, "adopt-note-only")
    assert wb.impacts(eid) == before_impacts


# ---------------------------------------------------------------------------
# Row 9: E27 unmarked v1 promptbasis + mixed v1+v2 + missing basis + export/restore + 0/7 counterexample
# ---------------------------------------------------------------------------
def test_row9_e27_v1_promptbasis_mixed_missing_export_restore_and_counterexample(tmp_path, monkeypatch):
    env = Env(tmp_path)
    pid, eid = env.new_episode(spec_overrides=dict(targetDuration="over_60"))
    env.adopt_story(eid)
    env.script(eid)
    wb = env.wb

    plan_v1 = _plan_75s_7segs()
    p_v1, _ = env.save_adopt(eid, "plan", plan_v1, "e27-p1")
    img = env.image(pid, eid)["versionId"]
    pr_doc = _scoped_prompts(env, plan_v1, img)
    pr_v1, _ = env.save_adopt(eid, "prompts", pr_doc, "e27-pr1")

    # Replace pr_v1's stored basis with unmarked v1 digests (exact historical E27 format).
    v1_map = promptbasis.legacy_hashes(plan_v1)
    with transaction(wb.db_path) as db:
        db.execute("UPDATE version_plan_basis SET segments=? WHERE version_id=?", (json.dumps(v1_map), pr_v1))

    # Counterexample explicitly preserved: naive direct comparison of v2 hashes against unmarked v1 gives 0/7 matches!
    v2_map = promptbasis.hashes(plan_v1)
    assert sum(v1_map.get(s) == v2_map.get(s) for s in v2_map) == 0

    with env.db() as db:
        m_same = promptbasis.match_segments(db, eid, pr_v1, plan_v1)
    assert len(m_same["matched"]) == 7

    # Split seg-03's last shot -> seg-04..07 shift global shot['order'] -> 6/7 STILL match!
    plan_v2 = copy.deepcopy(plan_v1)
    last = next(s for s in reversed(plan_v2["shots"]) if s["segment"] == "seg-03")
    idx = plan_v2["shots"].index(last)
    for later in plan_v2["shots"][idx + 1:]:
        later["order"] += 1
    plan_v2["shots"] = plan_v2["shots"][:idx] + [
        dict(last, id="seg-03_S03", duration_ms=1000, action="前段"),
        dict(last, id="seg-03_S04", order=last["order"] + 1, duration_ms=1000, action="后段"),
    ] + plan_v2["shots"][idx + 1:]
    p_v2, _ = env.save_adopt(eid, "plan", plan_v2, "e27-p2")

    with env.db() as db:
        m_split = promptbasis.match_segments(db, eid, pr_v1, plan_v2)
    assert m_split["matched"] == ["seg-01", "seg-02", "seg-04", "seg-05", "seg-06", "seg-07"]
    assert m_split["changed"] == ["seg-03"]
    assert m_split["segments"]["seg-04"]["verifiedVia"] == "v1_history_v2"

    # Locally update ONLY seg-03 in prompts -> creates mixed v1 (6 segs) + v2 (seg-03) basis -> 7/7 matched!
    pr_doc2 = copy.deepcopy(pr_doc)
    pr_doc2["segments"]["seg-03"]["txt"] += "\n补写seg-03后半动作。"
    pr_v2, _ = env.save_adopt(eid, "prompts", pr_doc2, "e27-pr2")
    with env.db() as db:
        stored_mixed = promptbasis.basis(db, pr_v2)
        assert promptbasis.algorithm(stored_mixed["seg-03"]) == "v2"
        assert promptbasis.algorithm(stored_mixed["seg-04"]) == "v1"
        m_mixed = promptbasis.match_segments(db, eid, pr_v2, plan_v2)
    assert len(m_mixed["matched"]) == 7

    # Historical prompt with missing basis must report 'unknown' (never backfilled from today's plan!)
    with monkeypatch.context() as history:
        history.setattr(promptbasis, "record", lambda *args, **kwargs: None)
        pr_hist = wb.save_manual(env.art(eid, "prompts")["id"], None, pr_doc, "hist-no-basis")["versionId"]
    with env.db() as db:
        m_hist = promptbasis.match_segments(db, eid, pr_hist, plan_v2)
    assert m_hist["matched"] == [] and len(m_hist["unknown"]) == 7

    # Project folder export + reopen + restore_version preserve identical v1/v2/unknown conclusions!
    export_dir = tmp_path / "exported_e27"
    wb.export_project_folder(pid, str(export_dir))
    replica = Workbench(export_dir, {})
    with sqlite3.connect(replica.db_path) as rdb:
        assert len(promptbasis.match_segments(rdb, eid, pr_v2, plan_v2)["matched"]) == 7
        assert len(promptbasis.match_segments(rdb, eid, pr_v1, plan_v2)["matched"]) == 6
        assert len(promptbasis.match_segments(rdb, eid, pr_hist, plan_v2)["unknown"]) == 7

    restored_mixed = replica.restore_version(pr_v2, pr_v2, "restore-mixed")["versionId"]
    restored_missing = replica.restore_version(pr_hist, pr_v2, "restore-missing")["versionId"]
    with sqlite3.connect(replica.db_path) as rdb:
        assert promptbasis.basis(rdb, restored_mixed) == stored_mixed
        assert len(promptbasis.match_segments(rdb, eid, restored_mixed, plan_v2)["matched"]) == 7
        assert len(promptbasis.match_segments(rdb, eid, restored_missing, plan_v2)["unknown"]) == 7


def test_prompt_format_only_by_submission_type():
    from workbench import formatrepair
    def check(value,kind,**limits):
        return formatrepair.can_repair_format_only(dict(result=value),failure_origin="envelope",
            stage="prompts",kind="draft",target_segment_id="seg-05",notes_only=kind=="notes",
            submission=dict(kind=kind,**limits),writable=("notes","segments"))
    events=dict(summary="A turn.",soundscape="Wind.",music="None",uses=["","A cup."],
                events=[dict(action="He looks."),dict(action="He turns.")])
    limits=dict(windows=2,identity=[True,False])
    assert check(dict(draft=events),"events",**limits)
    for bad in (dict(events,events=events["events"][:1]),dict(events,uses=["A cup.",""]),
                dict(events,soundscape=""),dict(events,events=[{},dict(action="Go.")])):
        assert not check(dict(draft=bad),"events",**limits)
    edit=dict(before="He waits.",after="He blinks.")
    assert check(dict(edits=[edit]),"edits")
    for edits in ([],[dict(before="He waits.")],[dict(edit,after="He waits.")]):
        assert not check(dict(edits=edits),"edits")
    assert check(dict(notes="杯子保留。"),"notes") and not check(dict(notes=" "),"notes")
    assert check(dict(segments={"seg-05":{"txt":"A complete shot."}}),"text")
    assert not check(dict(segments={"seg-01":{"txt":"Different shot."}}),"text")
    assert not check(dict(edits=[edit]),"events",**limits)
    assert not formatrepair.can_repair_format_only(dict(edits=[edit]),failure_origin="content",
               kind="draft",stage="prompts",target_segment_id="seg-05",submission=dict(kind="edits"))
