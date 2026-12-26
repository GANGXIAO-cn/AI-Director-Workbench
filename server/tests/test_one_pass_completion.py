"""Same-source intake, explicit resume and conditional corrections. No real executors."""
import json

import pytest

from test_asset_intake import basis, pads, patch, receipt
from test_videoformats import TEXT, WINDOWS, images
from test_continuous_wake import run_record
from workbench import contracts, videoformats
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.executors.fake import draft
from workbench.service import _precheck_classified


def envelope(**fields):
    return dict(schemaVersion=1, kind="draft", runId="r", inputFingerprint="a" * 64,
                baseVersionId=None, changes=[dict(targetId="art", field=k, value=v) for k, v in fields.items()])


@pytest.mark.parametrize("reverse", [False, True])
def test_invalid_report_fields_do_not_hide_readable_rows(reverse):
    report = envelope(issues="[{", productionNotes="[{", options='[{"changesCore":"bad"}]')
    if reverse:
        report["changes"].reverse()
    errors, _ = _precheck_classified(None, dict(id="r", input_hash="a" * 64, base_version_id=None),
                                     dict(stage="stress", artifact_id="art"), "draft", report)
    assert len(errors) == 3
    assert all(s in str(errors) for s in ("issues", "productionNotes", "options 第 1 项", "changesCore"))


def test_all_schema_positions_survive():
    doc = envelope()
    doc["changes"] = [dict(targetId="art", field=f"f{i}") for i in range(8)]
    errors = contracts.validate(doc)
    assert len(errors) == 8
    assert all(f"f{i}" in str(errors) for i in range(8))


def test_shot_number_does_not_mask_independent_timing():
    txt = TEXT.replace("0–2 s", "1–2 s").replace("[Shot 2]", "[Shot 7]")
    problems = videoformats.happywan_problems(txt, images(2), 5000, WINDOWS)
    assert len(problems) == 2
    assert "连续编号" in str(problems) and "第 1 个分镜窗口" in str(problems)
    with pytest.raises(ValueError, match="连续编号"):
        videoformats.window_spans(txt)


def start_pads(tmp_path, edits):
    env, eid = basis(tmp_path)
    wb = env.wb
    writer = env.role_executor(eid, "create", "asset_design")
    writer.script = [lambda r: draft(r, strategy="lightweight", assets=pads(), notes="原备注"),
                     *(lambda r, edit=edit: draft(r, assets=edit) for edit in edits)]
    rid = wb.create_task(eid, "asset_design", "按采用稿起草清单")["runId"]
    env.drain(rid)
    return env, eid, writer, rid


def test_progress_allows_one_more_only_on_unfinished_card(tmp_path):
    env, eid, writer, rid = start_pads(tmp_path, [[patch("off", "S09")], [patch("on", "S03")]])
    assert [r.attempt for r in writer.calls if r.run_id == rid] == [1, 2, 3]
    assert "红灯常亮" in writer.calls[-1].prompt and "灯灭待机" not in writer.calls[-1].prompt
    version, = env.art(eid, "asset_design")["versions"]
    assert version["content"]["notes"] == "原备注"
    assert [card["imageText"][0]["sceneId"] for card in version["content"]["assets"][9:11]] == ["S09", "S03"]
    assert not env.images.sent
    with env.db() as db:
        assert db.execute("SELECT format_attempts FROM run WHERE id=?", (rid,)).fetchone()[0] == 2
    assert not receipt(env.wb.store.run_dir(rid), 3)["problems"]


def test_same_model_explicit_resume_once_after_no_progress(tmp_path, monkeypatch):
    env, eid, writer, rid = start_pads(tmp_path, [[patch("off", "S02")]])
    wb = env.wb
    assert len([r for r in writer.calls if r.run_id == rid]) == 2
    cid = run_record(env, eid, stage="asset_design")
    with env.db() as db:
        stamp = wb._continuous_user_stamp(db, eid, [rid])
    wb._continuous_cursor(cid, queue=[rid], ownedRuns=[rid], runId=rid, progressStage="asset_design",
                          phase="draft", userStamp=stamp)
    wb._continuous_update(cid, state="failed", reason="原任务已补正一次，仍未通过：原校验")
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
    writer.script = [lambda r: draft(r, assets=[patch("off", "S09"), patch("on", "S03")])]
    before = len(writer.calls)
    wb.resume_continuous(cid, command_id="same-model")
    assert len(writer.calls) == before + 1
    assert not wb._continuous_record(cid)["cursor"]["queue"]
    assert len(env.art(eid, "asset_design")["versions"]) == 1
    wb.resume_continuous(cid, command_id="same-model")
    assert len(writer.calls) == before + 1 and not env.images.sent


@pytest.mark.parametrize("extra", [dict(id="wrong"), dict(id="off", notes="改备注")])
def test_unsafe_partial_change_never_earns_a_request(tmp_path, extra):
    env, eid, writer, rid = start_pads(tmp_path, [[patch("off", "S09"), extra]])
    assert [c.attempt for c in writer.calls if c.run_id == rid] == [1, 2]
    assert not env.art(eid, "asset_design")["versions"] and not env.images.sent


def test_live_publish_third_reply_preserves_two_sets_of_columns(tmp_path):
    from test_publish_correction import setup_copy, send, saved
    env, eid, writer, full = setup_copy(tmp_path, 3)
    first = dict(full, cues=full["cues"][:1])
    second = dict(cues=full["cues"][1:2], platforms=dict(youtube=dict(title="Wrong")))
    writer.script = [send(first), send(second), send(dict(cues=full["cues"][2:]))]
    rid = env.wb.create_task(eid, "publish", "音乐对位")["runId"]
    env.drain(rid)
    calls = [r for r in writer.calls if r.run_id == rid]
    assert [r.attempt for r in calls] == [1, 2, 3]
    assert calls[-1].schema["required"] == ["cues"]
    assert "cues.G03" in calls[-1].prompt and "cues.G02" not in calls[-1].prompt
    _, result = saved(env, rid)
    assert result["title"] == "Original title" and result["cues"] == full["cues"]


def test_third_card_reply_interrupted_before_merge_is_ingested_exactly_once(tmp_path, monkeypatch):
    from test_saved_reply_resume import resume_queue
    env, eid = basis(tmp_path)
    wb = env.wb
    writer = env.role_executor(eid, "create", "asset_design")
    writer.script = [lambda req: draft(req, strategy="lightweight", assets=pads()),
                     lambda req: draft(req, assets=[patch("off", "S09")]),
                     lambda req: draft(req, assets=[patch("on", "S03")])]
    rid = wb.create_task(eid, "asset_design", "起草")["runId"]

    class Interrupted(BaseException):
        pass

    capture = wb._capture_attempt_reply

    def interrupt(run_id, outcome, number):
        raw = capture(run_id, outcome, number)
        if number == 3:
            raise Interrupted
        return raw

    with monkeypatch.context() as m:
        m.setattr(wb, "_capture_attempt_reply", interrupt)
        with pytest.raises(Interrupted):
            env.drain(rid)
    with env.db() as db:
        assert db.execute("SELECT format_attempts FROM run WHERE id=?", (rid,)).fetchone()[0] == 2
        wb._finish(rid, "failed", reason="已收到回包，入库完成前服务中断", db=db)
    content = resume_queue(env, eid, rid, "asset_design", monkeypatch)
    assert [a["imageText"][0]["sceneId"] for a in content["assets"][9:11]] == ["S09", "S03"]
    assert len(env.art(eid, "asset_design")["versions"]) == 1
    assert len([c for c in writer.calls if c.run_id == rid]) == 3 and not env.images.sent


@pytest.mark.parametrize("progress", [True, False])
def test_board_progress_follows_original_batch_not_parent_or_error_text(tmp_path, progress):
    from test_plan_intake import spec, shots, make_shooting_episode
    from workbench.executors.fake import sections
    env, _, eid = make_shooting_episode(tmp_path, [spec("A"), spec("B", 2)], strict_schema=False)
    wb = env.wb

    def reply(req):
        sid, = json.loads(sections(req.prompt)["plan_batch"])["segmentIds"]
        times = (3000, 1000, 2000)
        if sid == "B" and req.attempt < 3:
            times = (3000, 1000 if progress and req.attempt == 2 else 1500, 1500)
        return dict(segments=[dict(id=sid, strategy="flex", purpose="进门")], shots=shots(sid, times))

    env.codex.script = [reply] * 4
    rid = wb.create_task(eid, "plan", "按段起草")["runId"]
    env.drain(rid)
    calls = [r for r in env.codex.calls if r.run_id == rid]
    assert [r.attempt for r in calls] == ([1, 1, 2, 3] if progress else [1, 1, 2])
    folder = wb.store.run_dir(rid) / "plan-batch-02"
    note = json.loads((folder / "validation-attempt-2.json").read_bytes())
    assert note["decision"]["allowed"] is progress
    assert note["fixed"] == (["B_S02.duration_ms"] if progress else [])
    versions = env.art(eid, "plan")["versions"]
    assert len(versions) == int(progress) and not env.images.sent
    if progress:
        assert "B_S02 观看窗口" not in calls[-1].prompt and "B_S03 观看窗口" in calls[-1].prompt
        assert [s["duration_ms"] for s in versions[0]["content"]["shots"]] == [3000, 1000, 2000] * 2


def test_review_all_unusable_positions_reported():
    from workbench.planreview import _normalize_batch_review
    raw = dict(observations=[{}, None], issues=[False, {}, {}])
    with pytest.raises(ValueError) as caught:
        _normalize_batch_review(raw, run_id="r", input_hash="f"*64, version_id="v", batch_seg_ids=["A"],
                                valid_setting_keys=set(), valid_decision_codes=set())
    assert str(caught.value).count("observations") == 2
    assert str(caught.value).count("issues") == 3


@pytest.mark.parametrize("when", ["before", "missing", "received"])
def test_third_board_reply_cannot_be_resubmitted_across_restart(tmp_path, monkeypatch, when):
    from test_plan_intake import spec, shots, make_shooting_episode
    env, _, eid = make_shooting_episode(tmp_path, [spec("A")], strict_schema=False)
    wb = env.wb

    class Interrupt(BaseException):
        pass

    def write(req):
        times = {1: (3000, 1500, 1500), 2: (3000, 1000, 1500), 3: (3000, 1000, 2000)}
        if when == "missing" and req.attempt == 3:
            raise Interrupt
        return dict(segments=[dict(id="A", strategy="flex", purpose="进门")], shots=shots("A", times[req.attempt]))

    env.codex.script = [write] * 4
    rid = wb.create_task(eid, "plan", "按段起草")["runId"]
    original = wb._send_run_request

    def interrupted(run, task, manifest, request, **kwargs):
        if when == "before" and request.attempt == 3:
            raise Interrupt
        result = original(run, task, manifest, request, **kwargs)
        if when == "received" and request.attempt == 3:
            raise Interrupt
        return result

    with monkeypatch.context() as m:
        m.setattr(wb, "_send_run_request", interrupted)
        with pytest.raises(Interrupt):
            env.drain(rid)
    with env.db() as db:
        wb._finish(rid, "failed", reason="服务重启时中断", db=db)
    assert wb.retry_run(rid)["runId"] == rid
    env.drain(rid)
    with env.db() as db:
        run = db.execute("SELECT status,reason FROM run WHERE id=?", (rid,)).fetchone()
    assert [r.attempt for r in env.codex.calls if r.run_id == rid] == [1, 2, 3]
    assert len(env.art(eid, "plan")["versions"]) == int(when != "missing")
    if when == "missing":
        assert run["status"] == "failed" and run["reason"] == "submission_unknown"
    else:
        assert run["status"] == "succeeded"
    assert not env.images.sent


def test_scene_review_earns_third_reply_only_for_its_own_fields(tmp_path):
    from test_plan_scene_parallel import _review, _make_two_scene_episode
    env, _, _, vid, *_ = _make_two_scene_episode(tmp_path)
    wb = env.wb

    def submit(req):
        if req.workdir.parent.name == "review-scene-01" and req.attempt < 3:
            return dict(decision="pass", observations=[dict(objectId="S01", evidence="已查" if req.attempt==2 else ""),
                                                       dict(objectId="S02", evidence="")], issues=[])
        return _review(req)

    env.codex.script = [submit] * 5
    rid = wb.submit_review(vid, "two-scenes")["runId"]
    env.drain(rid)
    by_scene = {n: [r.attempt for r in env.codex.calls if r.run_id == rid and r.workdir.parent.name == n]
                for n in ["review-scene-01", "review-scene-02"]}
    assert by_scene == {"review-scene-01": [1, 2, 3], "review-scene-02": [1]}
    assert wb.adoption_gate(vid)["review"]


def test_expert_recovered_json_earns_one_remaining_call_no_extra_creative_version(tmp_path):
    from test_bounded_judgments import finishing_fixture, reply, valid_answer
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb = env.wb
    wb.save_episode_expert(case["eid"], "codex")
    env.codex.script = [lambda req: dict(reply({})(req), reply="{"), reply(dict(value=5)), reply(dict(value=1))]
    before = len(env.codex.calls)
    answer, _ = wb._continuous_bounded_json(cid, "test", "one", "value=1", {}, valid_answer)
    assert answer == dict(value=1)
    assert len(env.codex.calls) == before + 3
    receipt = wb._continuous_record(cid)["cursor"]["judgmentReceipts"]["test:one"]
    assert len(receipt["attempts"]) == 3
    assert wb._continuous_bounded_json(cid, "test", "one", "value=1", {}, valid_answer)[0] == answer
    assert len(env.codex.calls) == before + 3


@pytest.mark.parametrize("source", ["task", "director", "handoff"])
def test_named_07_missing_card_is_added_without_rewriting_received_card(tmp_path, source):
    from test_asset_intake import prop
    env, eid = basis(tmp_path)
    wb = env.wb
    writer = env.role_executor(eid, "create", "asset_design")
    before = len(writer.calls)
    named = "必交素材卡：甲、乙"
    if source == "director":
        wb.add_decision(eid, named, "asset_design", "episode", [], "cards")
    options = dict(required_assets=["甲","乙"]) if source == "handoff" else {}
    writer.script = [lambda req: draft(req, strategy="lightweight", assets=[prop("甲")]),
                     lambda req: draft(req, assets=[prop("乙")])]
    rid = wb.create_task(eid, "asset_design", named if source == "task" else "按原任务交清单", **options)["runId"]
    env.drain(rid)
    calls = [r for r in writer.calls if r.run_id == rid]
    assert [r.attempt for r in calls] == [1, 2]
    assert "乙" in calls[1].prompt and "甲原始描述" not in calls[1].prompt
    check = receipt(wb.store.run_dir(rid), 1)["assetCheck"]
    assert check["expected"] == ["甲", "乙"] and check["missing"] == ["乙"] and check["matched"] == ["甲"]
    version, = env.art(eid, "asset_design")["versions"]
    assert version["content"]["assets"] == [prop("甲"), prop("乙")]
    assert not wb.adoption_gate(version["id"])["formatErrors"]
    art = env.art(eid, "asset_design")
    vid = wb.save_manual(art["id"], version["id"], dict(strategy="lightweight", assets=[prop("甲")]), "omit")["versionId"]
    gate = wb.adoption_gate(vid)
    assert gate["assetCheck"]["missing"] == ["乙"] and not gate["adoptable"]
    assert len(writer.calls) == before + 2 and not env.images.sent


def test_named_07_same_count_duplicate_cannot_stand_in_for_missing_card(tmp_path):
    from test_asset_intake import prop
    env, eid = basis(tmp_path)
    wb = env.wb
    writer = env.role_executor(eid, "create", "asset_design")
    before = len(writer.calls)
    writer.script = [lambda req: draft(req, strategy="lightweight", assets=[prop("甲"), prop("甲")])]
    rid = wb.create_task(eid, "asset_design", "必交素材卡：甲、乙")["runId"]
    env.drain(rid)
    check = receipt(wb.store.run_dir(rid), 1)["assetCheck"]
    assert check["received"] == 2 and check["missing"] == ["乙"]
    assert "甲 重号" in str(check["issues"]) and "乙" in str(check["issues"])
    assert len(writer.calls) == before + 1 and not env.art(eid, "asset_design")["versions"] and not env.images.sent


def test_07_permitted_reuse_satisfies_only_the_explicit_purpose(tmp_path):
    from test_plan_intake import make_shooting_episode, spec
    env, pid, eid = make_shooting_episode(tmp_path, [spec("A")], initial_assets=False)
    wb = env.wb
    wb.set_optional_stage(eid, "stress", True, "测试清单")
    wb.open_stage(eid, "asset_design")
    original = env.image(pid, eid, "玄关", "scene")["versionId"]
    with env.db() as db:
        db.execute("INSERT INTO library_entry(id,project_id,asset_version_id,usage,status,created_at) VALUES(?,?,?,?,?,?)",
                   ("room-private", pid, original, "hallway@v1 · 玄关", "approved", 0))
    env.codex.script = [lambda req: draft(req, strategy="lightweight", assets=[
        dict(id="原图", kind="scene", description="沿用原图", libraryRef="hallway@v1", imagePrompt="")])]
    rid = wb.create_task(eid, "asset_design", "玄关按交接使用", required_assets=[
        dict(id="玄关环境", allowLibraryRef="hallway@v1")])["runId"]
    env.drain(rid)
    version, = env.art(eid, "asset_design")["versions"]
    assert wb.adoption_gate(version["id"])["assetCheck"]["matched"] == ["玄关环境"]
    assert len(env.codex.calls) == 1 and not env.images.sent
    assert "room-private" not in env.codex.calls[0].prompt


def test_manual_07_list_waiters_do_not_get_a_rewrite_or_approval(tmp_path):
    from test_asset_intake import prop
    env, eid = basis(tmp_path)
    wb = env.wb
    art = env.art(eid, "asset_design")
    original = [pads()[9], prop("等上游", dependsOn=["off"]), prop("原封保留")]
    vid = wb.save_manual(art["id"], None, dict(strategy="lightweight", assets=original), "save-manual")["versionId"]
    writer = env.role_executor(eid, "create", "asset_design")
    count = len(writer.calls)
    gate = wb.adoption_gate(vid)
    assert "S01、S09" in str(gate["formatErrors"]) and gate["assetCheck"]["canRepair"]
    assert gate["assetCheck"]["waiting"] == [dict(card="等上游", requires="off")]
    assert len(writer.calls) == count
    writer.script = [lambda req: draft(req, assets=[patch("off", "S09")])]
    rid = wb.create_task(eid, "asset_design", "修正本次检查项", base_version_id=vid,
                         workspace_revision=env.art(eid, "asset_design")["revision"], repair_asset_checklist=True)["runId"]
    env.drain(rid)
    calls = [c for c in writer.calls if c.run_id == rid]
    assert len(calls) == 1 and len(writer.calls) == count + 1
    assert "等上游" not in calls[0].prompt and "原封保留" not in calls[0].prompt and "S09" in calls[0].prompt
    first, updated = env.art(eid, "asset_design")["versions"]
    assert first["content"]["assets"] == original and updated["content"]["assets"][1:] == original[1:]
    assert updated["content"]["assets"][0]["imageText"][0]["sceneId"] == "S09"
    assert wb.adoption_gate(updated["id"])["assetCheck"]["waiting"] == []
    assert env.art(eid, "asset_design")["adopted_version_id"] is None and not env.images.sent


def test_manual_07_identity_conflict_blocks_writer_even_when_another_card_is_editable(tmp_path):
    from test_asset_intake import prop
    from workbench.errors import Rejected
    env, eid = basis(tmp_path)
    art = env.art(eid, "asset_design")
    wb = env.wb
    original = [pads()[9], prop("乙"), prop("乙"), prop("丙", dependsOn=["乙"])]
    vid = wb.save_manual(art["id"], None, dict(strategy="lightweight", assets=original), "save-manual")["versionId"]
    before = len(env.codex.calls)
    gate = wb.adoption_gate(vid)
    assert not gate["assetCheck"]["canRepair"] and not gate["adoptable"]
    assert "S01、S09" in str(gate["formatErrors"]) and "重号" in str(gate["formatErrors"])
    with pytest.raises(Rejected, match="补正项"):
        wb.create_task(eid, "asset_design", "修正本次检查项", base_version_id=vid,
                       workspace_revision=env.art(eid, "asset_design")["revision"], repair_asset_checklist=True)
    assert len(env.codex.calls) == before and not env.images.sent


def test_manual_07_unsubmitted_problem_is_never_treated_as_verified(tmp_path):
    env, eid = basis(tmp_path)
    wb = env.wb
    art = env.art(eid, "asset_design")
    original = pads()
    vid = wb.save_manual(art["id"], None, dict(strategy="lightweight", assets=original), "manual")["versionId"]
    writer = env.role_executor(eid, "create", "asset_design")
    writer.script = [lambda req: draft(req, assets=[patch("off", "S09")]),
                     lambda req: draft(req, assets=[patch("on", "S03")])]
    rid = wb.create_task(eid, "asset_design", "只补本次清单问题", base_version_id=vid,
                         workspace_revision=env.art(eid, "asset_design")["revision"], repair_asset_checklist=True)["runId"]
    env.drain(rid)
    calls = [c for c in writer.calls if c.run_id == rid]
    assert [c.attempt for c in calls] == [1, 2]
    assert "红灯常亮" in calls[-1].prompt and "灯灭待机" not in calls[-1].prompt
    first, saved = env.art(eid,"asset_design")["versions"]
    assert first["content"]["assets"] == original and wb.adoption_gate(saved["id"])["formatErrors"] == []
    assert [card["imageText"][0]["sceneId"] for card in saved["content"]["assets"][9:11]] == ["S09", "S03"]
    checks = wb.run_checks(rid)
    assert not checks["incomplete"]
    rows = checks["groups"][0]["rows"]
    assert [row["count"] for row in rows] == [1,0] and rows[0]["sent"] and rows[1]["passed"]
    assert len(rows[1]["resolved"]) == 1
    assert "WARM" not in str(wb.run_checks(rid, summary=True))
    assert not env.images.sent

@pytest.mark.parametrize("stage", ["asset_design", "publish"])
@pytest.mark.parametrize("when", ["before", "missing", "received", "tampered", "before_ingest"])
def test_whole_interruption_never_reuses_prior_or_issues_a_fourth(tmp_path, monkeypatch, stage, when):
    from workbench.errors import Conflict
    from workbench import savedreply
    if stage == "publish":
        from test_publish_correction import setup_copy, send
        env, eid, writer, full = setup_copy(tmp_path, 3)
        replies = [send(dict(full, cues=full["cues"][:1])), send(dict(cues=full["cues"][1:2])),
                   send(dict(cues=full["cues"][2:]))]
    else:
        env, eid = basis(tmp_path)
        writer = env.role_executor(eid, "create", stage)
        replies = [lambda r: draft(r, strategy="lightweight", assets=pads()),
                   lambda r: draft(r, assets=[patch("off", "S09")]),
                   lambda r: draft(r, assets=[patch("on", "S03")])]
    wb = env.wb
    rid = wb.create_task(eid, stage, "按原要求补齐")["runId"]

    class Interrupted(BaseException):
        pass

    def write(req):
        if when == "missing" and req.attempt == 3:
            raise Interrupted
        return replies[req.attempt-1](req)

    original = wb._send_run_request

    def interrupted(run, task, manifest, request, **kwargs):
        if when == "before" and request.attempt == 3:
            raise Interrupted
        result = original(run, task, manifest, request, **kwargs)
        if when in ("received", "tampered") and request.attempt == 3:
            raise Interrupted
        return result

    def stop(*args, **kwargs):
        raise Interrupted

    writer.script = [write] * 4
    with monkeypatch.context() as m:
        m.setattr(wb, "_send_run_request", interrupted)
        if when == "before_ingest":
            m.setattr(wb, "_ingest", stop)
        with pytest.raises(Interrupted):
            env.drain(rid)
    if when == "tampered":
        directory = wb.store.run_dir(rid)
        (directory / "raw-response-3.txt").write_bytes((directory / "raw-response-2.txt").read_bytes())
    with env.db() as db:
        run = db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone()
        assert run["format_attempts"] == (1 if when == "before" else 2)
        reason, detail = wb._interrupted_result(db, run)
        wb._finish(rid, "failed", reason=reason, diagnostic=detail, db=db)
    if when in ("missing", "tampered"):
        assert reason == "submission_unknown"
        with pytest.raises(Conflict):
            wb.retry_run(rid)
    else:
        assert wb.retry_run(rid)["runId"] == rid
        env.drain(rid)
    versions = env.art(eid, stage)["versions"]
    if when in ("tampered", "missing"):
        assert not versions
        with env.db() as db:
            assert not savedreply.queue(wb, db, rid)
            assert db.execute("SELECT reason FROM run WHERE id=?", (rid,)).fetchone()[0] == "submission_unknown"
    else:
        assert len(versions) == 1
        content = versions[0]["content"]
        if stage == "publish":
            assert content["title"] == "Original title" and content["cues"] == full["cues"]
        else:
            assert [a["imageText"][0]["sceneId"] for a in content["assets"][9:11]] == ["S09", "S03"]
    assert [r.attempt for r in writer.calls if r.run_id == rid] == [1, 2, 3]
    assert not env.images.sent

@pytest.mark.parametrize("how", ["progress", "none", "drop", "rename", "ambiguous"])
def test_05_only_positive_evidence_on_original_scenes_allows_a_final_correction(tmp_path, how):
    from helpers import Env
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    writer = env.role_executor(eid, "create", "script")

    def screenplay(req):
        rows = [dict(id="A", action="开门" if req.attempt > 1 and how != "none" else ""),
                dict(id="B", action="回屋" if req.attempt == 3 else ""), dict(id="C", action="等候")]
        if req.attempt == 2:
            if how == "drop":
                rows.pop()
            elif how == "rename":
                rows[0]["id"] = "other"
            elif how == "ambiguous":
                rows[1]["id"] = "A"
        return draft(req, scenes=json.dumps(rows, ensure_ascii=False))

    writer.script = [screenplay] * 3
    rid = env.wb.create_task(eid, "script", "按原场写剧本")["runId"]
    env.drain(rid)
    calls = [c for c in writer.calls if c.run_id == rid]
    assert [c.attempt for c in calls] == ([1,2,3] if how == "progress" else [1,2])
    assert len(env.art(eid, "script")["versions"]) == int(how == "progress")
    if how == "progress":
        assert "第 2 场缺少" in calls[-1].prompt and "第 1 场缺少" not in calls[-1].prompt
    assert not env.images.sent


def test_06_only_a_fixed_issue_earns_one_more_call_and_no_new_cold_read(tmp_path):
    from test_stress_report_routing import prepare
    env, eid, _ = prepare(tmp_path)
    reviewer = env.role_executor(eid, "review", "stress")

    def report(req):
        issues = [dict(id=f"I{n}", stage="05", evidence="门锁", problem="动作", severity="normal" if req.attempt>n else "?")
                  for n in (1, 2)]
        return draft(req, scope="剧本", diagnosis="检查动作", issues=json.dumps(issues), options="[]", productionNotes="[]")

    reviewer.script = [report] * 3
    rid = env.wb.create_task(eid, "stress", "审查剧本", creation_role="review")["runId"]
    env.drain(rid)
    assert [c.attempt for c in reviewer.calls if c.run_id == rid] == [1,2,3]
    assert sum(c.run_id == rid + ":cold-read" for c in reviewer.calls) == 1
    assert len(env.art(eid, "stress")["versions"]) == 1 and not env.images.sent


@pytest.mark.parametrize("when", ["live", "before", "missing", "received"])
def test_09_corrected_window_and_frozen_success_are_independent(tmp_path, monkeypatch, when):
    from test_segmentwriting import finishing_fixture, segment_text
    from workbench.executors.fake import sections
    env, case, _, _ = finishing_fixture(tmp_path, through_plan=True)
    wb = env.wb
    eid = case["eid"]
    rid = wb.create_task(eid, "prompts", "逐段起草", prompt_images=False,
                         executor={"create":{"provider":"codex"}})["runId"]
    seen = []

    class Interrupted(BaseException):
        pass

    def write(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        seen.append((sid, req.attempt))
        if when == "missing" and req.attempt == 3:
            raise Interrupted
        text = segment_text(req, "He opens the door.")
        if sid == "G02" and req.attempt < 3:
            text = "走近" if req.attempt == 1 else segment_text(req, "走近")
        return draft(req, segments=json.dumps({sid:dict(txt=text, sound={})}))

    original = wb._send_run_request

    def interrupted(run, task, manifest, request, **kwargs):
        if when == "before" and request.attempt == 3:
            raise Interrupted
        result = original(run, task, manifest, request, **kwargs)
        if when == "received" and request.attempt == 3:
            raise Interrupted
        return result

    env.codex.script = [write] * 5
    if when == "live":
        env.drain(rid)
    else:
        with monkeypatch.context() as m:
            m.setattr(wb, "_send_run_request", interrupted)
            with pytest.raises(Interrupted):
                env.drain(rid)
        with env.db() as db:
            wb._finish(rid, "failed", reason="服务重启时中断", db=db)
        assert wb.retry_run(rid)["runId"] == rid
        env.drain(rid)
    assert seen == [("G01", 1), ("G02", 1), ("G02", 2), ("G02", 3)]
    assert len(env.art(eid, "prompts")["versions"]) == int(when != "missing")
    if when == "missing":
        with env.db() as db:
            assert db.execute("SELECT reason FROM run WHERE id=?", (rid,)).fetchone()[0] == "submission_unknown"
    assert not env.images.sent

def test_07_one_read_per_check_and_recheck_after_script_change(tmp_path):
    from workbench import assetintake
    from test_asset_intake import prop
    env, eid = basis(tmp_path)
    wb = env.wb
    cards = [prop(str(i), sceneIds=["S01", "S09"], imageText=[
        dict(object="垫子", position="左", text="WARM", sceneId=[]),
        dict(object="垫子", position="右", text="NONEXISTENT")]) for i in range(36)]
    with env.db() as db:
        queries = []
        db.set_trace_callback(queries.append)
        for n in (1, 2):
            check = assetintake.Check()
            wb._check_draft_cards(db, eid, cards, {}, check=check)
            if n == 1:
                assert len(check.issues) == 72 and {i["owner"] for i in check.issues} == {"writer"}
                assert all(i["index"] in (1, 2) for i in check.issues)
                db.execute("""UPDATE version SET content=replace(content,'WARM','COLD')
                    WHERE id=(SELECT adopted_version_id FROM artifact WHERE stage='script' AND episode_id=?)""", (eid,))
            else:
                assert all("多场出现" not in i["message"] for i in check.issues)
            assert len([s for s in queries if "SELECT v.content FROM artifact a JOIN version" in s]) == n
    assert not env.images.sent


def test_07_dependent_chain_waits_for_late_worksheet_errors_and_omits_writer_instructions(tmp_path):
    from test_asset_intake import prop, receive
    env, eid = basis(tmp_path)
    cards = [prop("甲", sceneIds=["NO-SUCH-SCENE"]), prop("乙", dependsOn=["甲"]), prop("丙", dependsOn=["乙"])]
    rid, calls, folder = receive(env, eid, cards, dict(assets=[dict(id="甲", sceneIds=["S01"])]))
    assert receipt(folder, 1)["assetCheck"]["waiting"] == [
        dict(card="乙", requires="甲"), dict(card="丙", requires="乙")]
    assert len(calls) == 2 and all(k not in calls[-1].prompt for k in ("乙", "丙"))
    version, = env.art(eid, "asset_design")["versions"]
    assert version["content"]["assets"][1:] == cards[1:] and not env.images.sent

def test_bad_envelope_column_does_not_mask_a_readable_problem():
    report = envelope(issues='[{"id":"I1","severity":"?"}]', productionNotes="[]", options='[{"changesCore":"bad"}]')
    report["changes"][1].pop("value")
    errors, _ = _precheck_classified(None, dict(id="r", input_hash="a" * 64, base_version_id=None),
                                     dict(stage="stress", artifact_id="art"), "draft", report)
    assert len(errors) == 3 and all(key in str(errors) for key in ("productionNotes", "severity", "changesCore"))
    report["inputFingerprint"] = "b" * 64
    errors, _ = _precheck_classified(None, dict(id="r", input_hash="a" * 64, base_version_id=None),
                                     dict(stage="stress", artifact_id="art"), "draft", report)
    assert len(errors) == 1 and "productionNotes" in errors[0]


def test_check_details_keep_identical_messages_on_different_cards_separate():
    from workbench.corrections import _check_row

    def entry(keys):
        return dict(phase="precheck", attempt=1, run="r", input="i", problems=["缺少出处"] * len(keys),
                    assetCheck=dict(received=3, checked=3, waiting=[], correction={"run":"r"},
                         issues=[dict(owner="writer", cards=[key], fields=["sceneId"], index=1, message="缺少出处")
                                 for key in keys]))
    first = entry(["A","B"])
    following = entry(["C","B"])
    row = _check_row(following, first, sent=False, summary=False)
    assert [(p["cards"],p["status"]) for p in row["problems"]] == [(["C"],"new"),(["B"],"pending")]
    assert len(row["resolved"]) == 1 and "A" in row["resolved"][0]
    assert _check_row(dict(following,input="other"),first,sent=False,summary=False)["resolved"] == []
    assert "problems" not in _check_row(first, {}, sent=False, summary=True)


@pytest.mark.parametrize("field", ["characters","rules","scenes"])
def test_known_positions_survive_reordering_and_cannot_be_fixed_by_dropping_rows(field):
    from workbench import corrections
    stage, first, second = {
        "characters":("characters", dict(id="A", name="甲", identity="客人", goal="", behavior="敲门"),
                       dict(id="B", name="乙", identity="", goal="问候", behavior="开门")),
        "rules":("world", dict(id="A", rule="", choiceImpact="甲"), dict(id="B", rule="门禁", choiceImpact="")),
        "scenes":("treatment", dict(id="A", heading="室内", event="", result="乙开门"),
                  dict(id="B", heading="室外", event="敲门", result="")),
    }[field]

    def check(rows):
        value = envelope(**{field:json.dumps(rows)})
        return dict(phase="precheck", problems=["待核实"], evidence=corrections.shape(value, dict(stage=stage,artifact_id="art")))

    original = check([first,second])
    fixed = {k:v or "补齐" for k,v in first.items()}
    assert corrections.verified_progress(original, check([second, fixed]))
    assert not corrections.verified_progress(original, check([second, first]))
    assert not corrections.verified_progress(original, check([fixed]))
    assert not corrections.verified_progress(original, check([second, fixed, fixed]))

def test_unusable_old_truncated_reply_explicitly_resumes_once_same_model(tmp_path, monkeypatch):
    from test_continuous_format_switch import make_run
    env, eid, cid, rid = make_run(tmp_path)
    wb = env.wb
    (wb.store.run_dir(rid)/"raw-response-2.txt").write_text('{"synopsis":')
    with transaction(wb.db_path) as db:
        wb._finish(rid, "failed", reason="回包两次不符合契约", diagnostic="正文截断", attempts=1, db=db)
        original = db.execute("SELECT requested_model FROM run WHERE id=?", (rid,)).fetchone()[0]
    wb._continuous_update(cid, state="failed", reason="旧记录正文截断")
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
    for cmd in ("explicit", "explicit", "late-tab"):
        wb.resume_continuous(cid, command_id=cmd, expected_run_id=rid)
    assert len(env.codex.calls)==1 and not env.ag.calls
    assert env.codex.calls[0].model == original
    assert len(env.art(eid, "story")["versions"]) == 1 and not env.images.sent


def test_image_assessment_can_resume_same_model_again_without_reissuing_image(tmp_path):
    from test_progress_and_image_assess_recovery import image_fixture, _text_reply, assessment, reply
    env, eid, vid = image_fixture(tmp_path)
    wb = env.wb
    cid = run_record(env,eid, stage="assets", phase="images", formatRound=0)
    start = len(env.codex.calls)
    before = env.images.sent
    env.codex.script = [_text_reply("原图观察明确，但没交结构化决定。")] * 3 + [reply([assessment(vid)])]

    def assess():
        return wb.assess_images(eid,[vid],"same-model-observation",need_key="bell",continuous_id=cid)

    with pytest.raises(Halt):
        assess()
    assert len(env.codex.calls)==start+2
    for number in (3,4):
        with transaction(wb.db_path) as db:
            db.execute("UPDATE continuous_run SET state='failed' WHERE id=?",(cid,))
            wb._claim_resume(db,cid)
        if number == 3:
            with pytest.raises(Halt):
                assess()
        else:
            assert assess()[0]["versionId"]==vid
            assert assess()[0]["verdict"]=="usable"
        assert len(env.codex.calls)==start+number
        assert len({c.model for c in env.codex.calls[start:]})==1
        assert env.images.sent==before and not wb._continuous_record(cid)["cursor"].get("nextRepair")


def test_legacy_remake_unknown_no_switch_instruction_and_same_reader_when_resolved(tmp_path):
    from workbench import remake_dispatch
    from workbench.errors import Rejected
    reader = dict(provider="api:test",model="same",binding="configured")
    marker = tmp_path / ("a"*32) / "work" / "api-dispatch-1.json"
    marker.parent.mkdir(parents=True)
    prior = dict(reader, state="submitted", attempt=1)
    marker.write_text(json.dumps(prior))
    with pytest.raises(Rejected, match="核对原请求.*沿用原型号") as exc:
        remake_dispatch.recover_legacy_batch(None,tmp_path,None,True,reader)
    assert "更换" not in str(exc.value) and json.loads(marker.read_text()) == prior
    marker.write_text(json.dumps(dict(prior,state="failed")))
    assert remake_dispatch.recover_legacy_batch(None,tmp_path,None,True,reader) is None


@pytest.mark.parametrize("extra", [
    dict(judgmentKind="image_prompt_check"),dict(judgmentKind="image_prompt_revision"),
    dict(judgmentKind="选图决定"),dict(judgmentKind="旧修图操作补齐"),dict(judgmentKind="九宫格修图"),
    dict(judgmentKind="素材提醒实图核验"),dict(imageAssessment={"id":"v"}),dict(remake=True),
    dict(stage="delivery"),dict(stage="video"),dict(stage="cut"),dict(purpose="image_assess"),
    dict(formatRepairOnly=True),dict(stageDialogue=dict(readOnly=True))])
def test_specialized_entries_keep_original_limits_even_with_a_stray_marker(extra):
    from workbench import corrections
    header = dict(dict(purpose="create",stage="asset_design",correctionLimit=2), **extra)
    assert not corrections.eligible(header)
    assert corrections.limit(header) == 1
    assert not corrections.state(header, 1, ["仍有缺项"], progress="已核实有进展")["allowed"]
    assert corrections.limit(dict(header, singleCorrection=True)) == 0

@pytest.mark.parametrize("when", ["live", "interrupted"])
def test_final_05_merge_preserves_valid_scene_and_first_fix(tmp_path, monkeypatch, when):
    from helpers import Env
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    wb = env.wb
    writer = env.role_executor(eid, "create", "script")

    def write(req):
        rows = [dict(id="A", action={1:"",2:"开门",3:"越界重写"}[req.attempt]),
                dict(id="B", action="回屋" if req.attempt == 3 else ""),
                dict(id="C", action="等候" if req.attempt < 3 else "擅改")]
        if req.attempt == 3:
            rows.reverse()
        return draft(req, scenes=json.dumps(rows))

    writer.script = [write] * 3
    rid = wb.create_task(eid, "script", "按场写")["runId"]
    if when == "live":
        env.drain(rid)
    else:
        class Stop(BaseException):
            pass
        dispatch = wb._send_run_request
        def interrupt(run, task, manifest, request, **kwargs):
            result = dispatch(run, task, manifest, request, **kwargs)
            if request.attempt == 3:
                raise Stop
            return result
        with monkeypatch.context() as m:
            m.setattr(wb, "_send_run_request", interrupt)
            with pytest.raises(Stop):
                env.drain(rid)
        wb._finish(rid, "failed", reason="服务重启时中断")
        assert wb.retry_run(rid)["runId"] == rid
        env.drain(rid)
    version, = env.art(eid, "script")["versions"]
    assert [(s["id"],s["action"]) for s in version["content"]["scenes"]] == [
        ("A","开门"),("B","回屋"),("C","等候")]
    assert [r.attempt for r in writer.calls if r.run_id==rid] == [1,2,3]

@pytest.mark.parametrize("switch", [False,True])
def test_explicit_05_after_three_replies_keeps_verified_rows(tmp_path, switch):
    from helpers import Env
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.adopt_story(eid)
    wb = env.wb
    writer = env.role_executor(eid, "create", "script")

    def screenplay(req):
        rows = [dict(id="A",action="开门" if req.attempt >= 2 else ""), dict(id="B",action=""),
                dict(id="C",action="等候")]
        return draft(req,scenes=json.dumps(rows,ensure_ascii=False))

    writer.script = [screenplay] * 3
    rid = wb.create_task(eid,"script","完整剧本")["runId"]
    env.drain(rid)
    assert [c.attempt for c in writer.calls if c.run_id == rid]==[1,2,3]
    assert not env.art(eid,"script")["versions"]
    writer.script = [lambda req: draft(req,scenes=json.dumps([dict(id="C",action="擅改"),
        dict(id="A",action="重写"), dict(id="B",action="进屋")]))]
    before = len(writer.calls)
    if switch:
        wb.save_stage_executor(env.art(eid,"script")["id"],"create",writer.name,"another-writer")
    fresh = wb.retry_run(rid,command_id="once")["runId"]
    env.drain(fresh)
    assert wb.retry_run(rid,command_id="once")["runId"] == fresh
    assert len(writer.calls)==before+1
    assert writer.calls[-1].model == ("another-writer" if switch else writer.calls[-2].model)
    assert "第 2 场缺少" in writer.calls[-1].prompt and "第 1 场缺少" not in writer.calls[-1].prompt
    version, = env.art(eid,"script")["versions"]
    assert [row["action"] for row in version["content"]["scenes"]] == ["开门","进屋","等候"]
    assert not env.images.sent


@pytest.mark.parametrize("pause_before", [2, 3])
def test_pause_after_a_received_card_draft_resumes_only_the_unsent_correction(tmp_path, monkeypatch, pause_before):
    env, eid = basis(tmp_path)
    wb = env.wb
    writer = env.role_executor(eid, "create", "asset_design")
    rid = wb.create_task(eid, "asset_design", "按原要求补齐")["runId"]
    cid = run_record(env, eid, stage="asset_design", progressStage="asset_design", phase="draft")
    with env.db() as db:
        stamp = wb._continuous_user_stamp(db, eid, [rid])
    wb._continuous_cursor(cid, queue=[rid], ownedRuns=[rid], runId=rid, userStamp=stamp)

    def answer(req):
        if req.attempt == pause_before - 1:
            wb.pause_continuous(cid)
        if req.attempt == 1:
            return draft(req, strategy="lightweight", assets=pads(), notes="保留首稿备注")
        return draft(req, assets=[patch("off", "S09") if req.attempt == 2 else patch("on", "S03")])

    writer.script = [answer] * 4
    before = len(writer.calls)
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
    with pytest.raises(Halt):
        wb._continuous_execute(cid)
    assert wb._continuous_record(cid)["state"] == "paused"
    assert not wb.pending_runs()
    assert [c.attempt for c in writer.calls[before:]] == list(range(1, pause_before))
    with env.db() as db:
        assert db.execute("SELECT format_attempts FROM run WHERE id=?", (rid,)).fetchone()[0] == pause_before - 2
    assert not (wb.store.run_dir(rid) / f"validation-attempt-{pause_before}.json").exists()
    assert not env.art(eid, "asset_design")["versions"]
    wb.resume_continuous(cid, command_id="resume-paused-card")
    wb.resume_continuous(cid, command_id="resume-paused-card")
    assert [(c.run_id, c.attempt) for c in writer.calls[before:]] == [(rid, 1), (rid, 2), (rid, 3)]
    assert "红灯常亮" in writer.calls[-1].prompt and "灯灭待机" not in writer.calls[-1].prompt
    version, = env.art(eid, "asset_design")["versions"]
    assert version["content"]["notes"] == "保留首稿备注"
    assert [card["imageText"][0]["sceneId"] for card in version["content"]["assets"][9:11]] == ["S09", "S03"]
    assert not env.images.sent


@pytest.mark.parametrize("raw_case", ["truncated", "absent", "replaced"])
def test_pause_after_schema_rejection_requires_the_original_evidence(tmp_path, monkeypatch, raw_case):
    from workbench.executors.base import ExecOutcome
    env, eid = basis(tmp_path)
    wb = env.wb
    writer = env.role_executor(eid, "create", "asset_design")
    rid = wb.create_task(eid, "asset_design", "首稿收齐后补交")["runId"]
    cid = run_record(env, eid, stage="asset_design", progressStage="asset_design", phase="draft")
    raw = wb.store.run_dir(rid) / "raw-response-1.txt"

    def reject(req):
        if raw_case != "absent":
            raw.write_text('{"assets": [', encoding="utf-8")
        wb.pause_continuous(cid)
        return ExecOutcome(False, error_class="schema", diagnostic="清单结构无法读取")

    writer.script = [reject, lambda req: draft(req, strategy="lightweight", assets=pads(), notes="完整清单"),
                     lambda req: draft(req, assets=[patch("on", "S03"), patch("off", "S09")])]
    before = len(writer.calls)
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_execute)
    with pytest.raises(Halt):
        wb._continuous_execute(cid, rid)
    assert wb._continuous_record(cid)["state"] == "paused" and len(writer.calls) == before + 1
    if raw_case == "replaced":
        raw.write_text("意外替换", encoding="utf-8")
    if raw_case == "truncated":
        wb.resume_continuous(cid, command_id="resume-after-format-error")
        assert [(r.run_id, r.attempt) for r in writer.calls[before:]] == [(rid,1), (rid,2), (rid,3)]
        assert "红灯常亮" in writer.calls[-1].prompt and "灯灭待机" in writer.calls[-1].prompt
        version, = env.art(eid, "asset_design")["versions"]
        assert len(version["content"]["assets"]) == 18 and version["content"]["notes"] == "完整清单"
    else:
        with pytest.raises(Halt):
            wb.resume_continuous(cid, command_id="resume-after-format-error")
        expected = [1] if raw_case == "replaced" else [1, 2]
        assert [c.attempt for c in writer.calls[before:]] == expected
        assert not env.art(eid, "asset_design")["versions"]
    assert not env.images.sent


def test_mixed_07_order_keeps_the_protected_card_and_its_waiter_out_of_the_wrong_repair(tmp_path):
    from copy import deepcopy
    from test_asset_card_role_text import passengers
    from test_asset_intake import prop
    from workbench import imageproof

    env, eid, card, _ = passengers(tmp_path)
    wb = env.wb
    sign = prop("站牌", sceneIds=["场01"])
    waiting = prop("背板", sceneIds=["场01"], dependsOn=[card["id"]])
    proofs = {item["id"]: dict(eid=eid, raw=item["imagePrompt"], context=dict(card=item))
              for item in (sign, card, waiting)}
    original = deepcopy(proofs)
    before = len(env.codex.calls)
    first = dict(id="站牌", target="lettering", reason="补正 GOLD 出处")
    second = dict(id=card["id"], target="event", removeText="灰白色毛发", reason="去掉受保护的毛色")
    request = dict(action="revise", findings=[first, second], assetIds=["站牌", card["id"]],
                   localEdit=[dict(field="assets", id=a["id"], target=a["target"]) for a in (first, second)])

    for _ in range(2):
        conflicts = imageproof.ruling_conflicts(wb, proofs, request)
        assert len(conflicts)==1 and "灰白色毛发" in conflicts[0] and card["id"] in conflicts[0]
        assert not imageproof.approved(proofs, request)
    accepted = dict(request, findings=[first, dict(second, target="fixed")], editableApproved=True,
                    approvedPromptKeys=[card["id"]])
    assert not imageproof.ruling_conflicts(wb, proofs, accepted)
    one = imageproof.editable_ruling(accepted, decision="adopt")
    assert one["assetIds"] == ["站牌"] and one["findings"] == [first]
    assert [x["id"] for x in one["localEdit"]] == ["站牌"]
    assert imageproof.approved(proofs, one) == {card["id"]}

    together = dict(request, findings=[first, dict(second, removeText="小行李箱", reason="改行李的位置")])
    assert not imageproof.ruling_conflicts(wb, proofs, together)
    both = imageproof.editable_ruling(together, decision="adopt")
    assert [x["id"] for x in both["localEdit"]] == ["站牌", card["id"]]
    assert not imageproof.approved(proofs, both)
    assert proofs == original and not env.images.sent and len(env.codex.calls) == before


def test_07_adoption_check_preserves_raw_positions_after_a_damaged_card(tmp_path):
    from test_asset_intake import prop
    env, eid = basis(tmp_path)
    wb = env.wb
    art = env.art(eid, "asset_design")
    cards = [prop("甲"), pads()[9], prop("乙", sceneIds=["S01"], imageText=[
        dict(object="灯面", position="左", text="WARM")])]
    vid = wb.save_manual(art["id"], None, dict(strategy="lightweight", assets=cards), "manual-positions")["versionId"]
    cards[0] = None
    damaged = json.dumps(dict(strategy="lightweight", assets=cards), ensure_ascii=False)
    with transaction(wb.db_path) as db:
        db.execute("UPDATE version SET content=? WHERE id=?", (damaged, vid))
    with env.db() as db:
        before = db.total_changes
        one = wb.adoption_gate(vid, db)
        assert one == wb.adoption_gate(vid, db)
        assert db.total_changes == before
        assert db.execute("SELECT content FROM version WHERE id=?", (vid,)).fetchone()[0] == damaged
    report = one["assetCheck"]
    assert (report["received"], report["checked"]) == (3, 2)
    assert not report["canRepair"] and not one["adoptable"]
    assert any(i.get("rows") == [1] and i["owner"] == "identity" for i in report["issues"])
    assert [i["rows"] for i in report["issues"] if i.get("cards") == ["off"] and i.get("index") == 1] == [[2]]
    assert not env.images.sent
