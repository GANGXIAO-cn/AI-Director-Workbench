"""Exercise both independent 08 requests and the ordinary expert receipt path."""
import json
from threading import Barrier

import pytest

from test_continuous_wake import run_record
from test_plan_scene_review import _make_two_scene_episode
from test_revision_review import discussion
from workbench.continuous import Halt
from workbench.executors import responses_api
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import sections


def _review(req):
    packet = json.loads(sections(req.prompt)["reviewed_version"])
    return dict(decision="pass", issues=[], observations=[
        dict(objectId=shot["id"], unit="shot", anchor="动作", evidence=packet["reviewScene"] + "已核实")
        for shot in packet["shots"]
    ])


def test_all_clear_two_parallel_scenes_have_complete_evidence_and_independent_receipts(tmp_path):
    env, _, eid, vid, img, script, plan = _make_two_scene_episode(tmp_path)
    wb = env.wb
    wb.add_decision(eid, "第二场独有指令", "plan", "scenes", ["SC02"], "for-second")
    wb.add_decision(eid, "本集通用拍摄要求", "plan", "episode", [], "for-all")
    pair = Barrier(2, timeout=10)
    reviewed, ruled = [], []

    def independent(req):
        reviewed.append(json.loads(sections(req.prompt)["reviewed_version"])["reviewScene"])
        pair.wait()
        return _review(req)

    def expert(req):
        packet = json.loads(sections(req.prompt)["judgment_materials"])
        sc = packet["reviewScene"]
        ruled.append((req, packet))
        pair.wait()
        return discussion(req, action="adopt", reason=sc+"完成")

    env.codex.script = [independent, independent, expert, expert]
    env.drain(wb.submit_review(vid, "all-clear")["runId"])
    cid = run_record(env, eid, stage="plan")
    candidate = next(v for v in env.art(eid, "plan")["versions"] if v["id"] == vid)
    gate = wb.adoption_gate(vid)
    assert gate["review"] and not gate["blocking"]
    assert wb._stage_ruling(cid, "plan", candidate, gate) == "SC01：SC01完成；SC02：SC02完成"
    assert reviewed == ["SC01", "SC02"]
    assert [p["reviewScene"] for _, p in ruled] == reviewed
    assert len({req.run_id for req, _ in ruled}) == 2
    for req, packet in ruled:
        scene = packet["reviewScene"]
        other = "SC02" if scene == "SC01" else "SC01"
        ids = [s["id"] for s in script["shootingSegments"] if s["sceneId"] == scene]
        shots = [s for s in plan["shots"] if s["segment"] in ids]
        assert [s["id"] for s in packet["segments"]] == ids
        assert [s["id"] for s in packet["scriptSegments"]] == ids
        assert packet["scriptScenes"] == [s for s in script["scenes"] if s["id"] == scene]
        assert [s["id"] for s in packet["shots"]] == [s["id"] for s in shots]
        assert [s["objectId"] for s in packet["review"]["observations"]] == [s["id"] for s in shots]
        assert packet["review"]["decision"] == "pass" and not packet["issues"]
        assert len(req.images) == 1 and packet["imageIds"] == [img]
        assert other + "-S01" not in req.prompt and "MARKER_" + other not in req.prompt
        assert "本集通用拍摄要求" in req.prompt
        assert ("第二场独有指令" in req.prompt) == (scene == "SC02")
    cursor = wb._continuous_record(cid)["cursor"]
    assert not cursor["queue"]
    assert {r["runId"] for r in cursor["judgmentReceipts"].values()} == {r.run_id for r, _ in ruled}
    assert set(cursor["ownedRuns"]) == {r.run_id for r, _ in ruled}
    # Same frozen evidence: no new task. A scene-only decision refreshes that scene alone.
    wb._stage_ruling(cid, "plan", candidate, gate)
    assert len(env.codex.calls) == 4
    wb.add_decision(eid, "第一场新要求", "plan", "scenes", ["SC01"], "for-first")
    env.codex.script = [lambda req: discussion(req, action="adopt", reason="第一场复核")]
    assert wb._stage_ruling(cid, "plan", candidate, gate) == "SC01：第一场复核；SC02：SC02完成"
    assert len(env.codex.calls) == 5
    assert "第一场新要求" in env.codex.calls[-1].prompt


def test_two_interrupted_reviews_retrieve_original_submissions_without_reposting(tmp_path, monkeypatch):
    env, _, _, vid, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    rid = wb.submit_review(vid, "both-pending")["runId"]
    pair = Barrier(2, timeout=10)
    retrieved = []

    def submit(req):
        receipt = dict(api="responses", state="submitted", responseId=req.workdir.parent.name,
                       provider="codex", binding="offline", runId=rid, purpose=req.purpose, attempt=1)
        (req.workdir / "api-dispatch-1.json").write_text(json.dumps(receipt))
        pair.wait()
        return ExecOutcome(False, error_class="submission_unknown", diagnostic="已受理")

    def retrieve(req, receipt, key):
        retrieved.append((receipt["responseId"], req.workdir.parent.name))
        return ExecOutcome(True, structured=_review(req))

    env.codex.script = [submit, submit]
    env.drain(rid)
    monkeypatch.setattr(env.codex, "config", lambda: dict(binding="offline", auth="none"), raising=False)
    monkeypatch.setattr(responses_api, "retrieve_background", retrieve)
    assert wb.retry_run(rid)["runId"] == rid
    env.drain(rid)
    assert retrieved == [(f"review-scene-{n:02}", f"review-scene-{n:02}") for n in (1, 2)]
    assert len(env.codex.calls) == 2 and wb.adoption_gate(vid)["review"]


def test_pause_drains_parallel_expert_receipts_and_resumes_unstarted_scene(tmp_path):
    from test_three_scene_resume_v11 import _episode
    env, eid, vid = _episode(tmp_path)
    wb = env.wb
    env.codex.script = [_review] * 3
    env.drain(wb.submit_review(vid, "three-scenes")["runId"])
    cid = run_record(env, eid, stage="plan")
    candidate = next(v for v in env.art(eid, "plan")["versions"] if v["id"] == vid)
    gate = wb.adoption_gate(vid)
    pair = Barrier(2, timeout=10, action=lambda: wb.pause_continuous(cid))
    seen = []

    def expert(req):
        scene = json.loads(sections(req.prompt)["judgment_materials"])["reviewScene"]
        seen.append(scene)
        if scene != "SC03":
            pair.wait()
        return discussion(req, action="adopt", reason=scene)

    env.codex.script = [expert] * 3
    with pytest.raises(Halt):
        wb._stage_ruling(cid, "plan", candidate, gate)
    paused = wb._continuous_record(cid)
    assert paused["state"] == "paused" and seen == ["SC01", "SC02"]
    assert {r["result"]["reason"] for r in paused["cursor"]["judgmentReceipts"].values()} == set(seen)
    wb._continuous_update(cid, state="running", pause_requested=0)
    assert wb._stage_ruling(cid, "plan", candidate, gate) == "SC01：SC01；SC02：SC02；SC03：SC03"
    assert seen == ["SC01", "SC02", "SC03"]


@pytest.mark.parametrize("pending", ["SC01", "SC02"])
def test_mixed_scene_failure_retrieves_before_retrying_only_the_failed_scene(tmp_path, monkeypatch, pending):
    env, _, _, vid, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    rid = wb.submit_review(vid, "mixed")["runId"]
    pair = Barrier(2, timeout=10)
    retrieved, sent = [], []
    failed = "SC02" if pending == "SC01" else "SC01"

    def scene(req):
        return json.loads(sections(req.prompt)["reviewed_version"])["reviewScene"]

    def submit(req):
        name = scene(req)
        sent.append(name)
        pair.wait()
        if name == failed:
            return ExecOutcome(False, error_class="timeout", diagnostic="本场未返回")
        receipt = dict(api="responses", state="submitted", responseId=name,
                       provider="codex", binding="offline", runId=rid, purpose=req.purpose, attempt=1)
        (req.workdir / "api-dispatch-1.json").write_text(json.dumps(receipt))
        return ExecOutcome(False, error_class="submission_unknown", diagnostic="已受理")

    def retrieve(req, receipt, key):
        retrieved.append((receipt["responseId"], scene(req)))
        receipt.update(state="received", responseStatus="completed")
        (req.workdir / "api-dispatch-1.json").write_text(json.dumps(receipt))
        return ExecOutcome(True, structured=_review(req))

    def retry(req):
        sent.append(scene(req))
        return _review(req)

    monkeypatch.setattr(env.codex, "config", lambda: dict(binding="offline", auth="none"), raising=False)
    monkeypatch.setattr(responses_api, "retrieve_background", retrieve)
    env.codex.script = [submit, submit, retry]
    env.drain(rid)
    assert wb.retry_run(rid)["runId"] == rid
    env.drain(rid)
    assert retrieved == [(pending, pending)] and len(env.codex.calls) == 2
    with env.db() as db:
        status = db.execute("select status,reason,diagnostic from run where id=?", (rid,)).fetchone()
    assert tuple(status) == ("failed", "timeout", failed+"：本场未返回")
    env.drain(wb.retry_run(rid)["runId"])
    assert sent == ["SC01", "SC02", failed] and len(env.codex.calls) == 3
    assert wb.adoption_gate(vid)["review"]


def test_pause_before_review_correction_resumes_attempt_two_only(tmp_path):
    env, _, eid, vid, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    rid = wb.submit_review(vid, "pause-correction")["runId"]
    cid = run_record(env, eid, stage="plan")
    pair = Barrier(2, timeout=10, action=lambda: wb.pause_continuous(cid))

    def submit(req):
        pair.wait()
        if "分镜-SC01.json" in req.prompt:
            return dict(decision="pass", observations=[], issues=[])
        return _review(req)

    env.codex.script = [submit, submit, _review]
    with pytest.raises(Halt):
        wb._continuous_execute(cid, rid)
    assert wb._continuous_record(cid)["state"] == "paused" and not wb.pending_runs()
    wb._continuous_update(cid, state="running", pause_requested=0)
    wb._continuous_execute(cid)
    assert [(req.workdir.parent.name, req.attempt) for req in env.codex.calls] == [
        ("review-scene-01", 1), ("review-scene-02", 1), ("review-scene-01", 2)]
    assert wb.adoption_gate(vid)["review"]


def test_saved_second_scene_is_checked_before_the_missing_first_scene(tmp_path, monkeypatch):
    from workbench import planreview
    from workbench.storage import canonical, sha256_bytes
    env, _, _, vid, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    original = planreview.review_plan_segments

    def resume(wb, run, task, manifest, entries):
        basis = sha256_bytes(canonical([(e["role"], e["name"], e["sha256"]) for e in entries]))
        saved = dict(decision="pass", issues=[], observations=[dict(
            objectId="SC02-S01", unit="segment", anchor="本场", evidence="第二场原始回包")])
        manifest["_savedUnit"] = dict(segment="SC02", basis=basis, result=saved)
        return original(wb, run, task, manifest, entries)

    monkeypatch.setattr(planreview, "review_plan_segments", resume)
    env.codex.script = [_review]
    rid = wb.submit_review(vid, "saved-second")["runId"]
    env.drain(rid)
    assert [req.workdir.parent.name for req in env.codex.calls] == ["review-scene-01"]
    combined = json.loads((wb.store.run_dir(rid) / "result.json").read_bytes())
    assert [r["evidence"] for r in combined["observations"]] == ["SC01已核实"] * 6 + ["第二场原始回包"]


def test_expert_cross_scene_request_corrects_only_its_own_reply(tmp_path):
    env, _, eid, vid, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb
    env.codex.script = [_review] * 2
    env.drain(wb.submit_review(vid, "review-correction")["runId"])
    cid = run_record(env, eid, stage="plan")
    candidate = next(v for v in env.art(eid, "plan")["versions"] if v["id"] == vid)
    pair = Barrier(2, timeout=10)
    seen = []

    def expert(req):
        sc = json.loads(sections(req.prompt)["judgment_materials"])["reviewScene"]
        seen.append(sc)
        if len(seen) <= 2:
            pair.wait()
            if sc == "SC01":
                return discussion(req, action="revise", reason="误指另一场",
                                  segments=["SC02-S01"], wholeSegments=["SC02-S01"])
        return discussion(req, action="adopt", reason=sc+"已核对")

    env.codex.script = [expert] * 3
    assert wb._stage_ruling(cid, "plan", candidate, wb.adoption_gate(vid)) == "SC01：SC01已核对；SC02：SC02已核对"
    assert seen == ["SC01", "SC02", "SC01"]
    assert len(env.codex.calls) == 5
    cursor = wb._continuous_record(cid)["cursor"]
    assert not cursor.get("nextRepair") and not cursor["queue"]
    receipts = cursor["judgmentReceipts"]
    assert len(receipts["采用决定:"+vid+":scene:SC01"]["attempts"]) == 2
    assert len(receipts["采用决定:"+vid+":scene:SC02"]["attempts"]) == 1


def test_review_references_project_both_forms_of_stored_scene_ids():
    from workbench.boardsegments import _scene_reference
    row = dict(adoptedUses=[dict(scene_ids=["S01", "S02"], description="共享参考")],
               assessment=dict(assessedUse=dict(scene_ids='["S01","S02"]'), verdict="usable"))
    scoped = _scene_reference(row, "S01", ["S01", "S02"])
    assert scoped["adoptedUses"][0]["scene_ids"] == ["S01"]
    assert scoped["assessment"]["assessedUse"]["scene_ids"] == ["S01"]
    assert row["adoptedUses"][0]["scene_ids"] == ["S01", "S02"]
    assert row["assessment"]["assessedUse"]["scene_ids"] == '["S01","S02"]'
