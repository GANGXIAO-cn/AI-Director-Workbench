"""Regression tests for Batch 2 & 3 system rules compliance fixes."""
import json

from helpers import Env
from workbench.db import connect, dumps, transaction
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import draft
from workbench import filmedit, productionmusic, videoqueue, videosegment, workflow


def test_supplement_conflict_judgment_uses_expert_not_writer(tmp_path):
    from test_continuous_finishing import finishing_fixture
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case["eid"]
    wb.save_episode_expert(eid, "antigravity")
    env.ag.script = [
        lambda req: dict(
            draft(req),
            kind="discussion",
            changes=[],
            directorRequest="",
            reply=json.dumps({"conflict": True, "keep": "existing", "reason": "沿用上游已登记设定"}, ensure_ascii=False),
        )
    ]
    before_codex = len(env.codex.calls)
    before_ag = len(env.ag.calls)
    res = wb._supplement_judgment(
        cid,
        "plan",
        {"id": "sup-1", "subject": "门锁", "statement": "门锁始终反锁"},
        {"subject": "门锁", "statement": "门锁本来开着"},
        {"shots": []},
    )
    assert res["conflict"] is True and res["keep"] == "existing"
    assert len(env.ag.calls) == before_ag + 1
    assert len(env.codex.calls) == before_codex


def test_video_critical_join_failure_preserves_expert_decision_options(tmp_path, monkeypatch):
    folder = tmp_path / "seg"
    (folder / "expert").mkdir(parents=True)
    video = folder / "result.mp4"
    video.write_bytes(b"fake-mp4-bytes")
    from workbench.storage import file_sha256
    sha = file_sha256(video)
    (folder / "trial.json").write_text(json.dumps({"status": "downloaded", "sha256": sha}), encoding="utf-8")

    root = tmp_path / "delivery_root"
    src_dir = root / "交接来源"
    src_dir.mkdir(parents=True)
    script_path = src_dir / "剧本.json"
    board_path = src_dir / "制作方案.json"
    script_path.write_text(json.dumps({"shootingSegments": [{"id": "G01", "action": "开门"}]}), encoding="utf-8")
    board_path.write_text(json.dumps({"shots": [{"id": "S01", "segment": "G01", "action": "开门"}]}), encoding="utf-8")
    (root / "manifest.json").write_text(
        json.dumps({"files": {"交接来源/剧本.json": file_sha256(script_path), "交接来源/制作方案.json": file_sha256(board_path)}}),
        encoding="utf-8",
    )

    from workbench import videoreview
    monkeypatch.setattr(videosegment, "episode_expert", lambda *a, **kw: (None, {}, {}, root))
    monkeypatch.setattr(
        videoreview,
        "visual_review",
        lambda *a, **kw: {
            "evidence": {"sha256": sha},
            "visualReview": {
                "decision": "局部返工",
                "usableStart": 0.0,
                "usableEnd": 4.0,
                "join": "关键承接失败",
                "affectedShots": [1],
                "localChange": "修正开门手势",
                "reason": "与前段承接有偏差",
                "cutAdvice": "",
                "observations": [],
            },
        },
    )
    captured_options = []
    def fake_verdict(data, delivery, role, purpose, out, prompt, schema, *a, **kw):
        captured_options.append(schema["properties"]["action"]["enum"])
        return {"result": {"action": "采用并附剪点", "reason": "微调剪点即可承接，无需重拍"}}

    monkeypatch.setattr(videoreview, "media_verdict", fake_verdict)
    res = videosegment.review(tmp_path, "d1", "G01", folder, [], [], [])
    assert set(captured_options[0]) == {"采用", "采用并附剪点", "局部返工"}
    assert res["visualReview"]["decision"] == "采用并附剪点"


def test_soundtrack_view_and_handoff_explicitly_mark_unlistened(tmp_path):
    q = videoqueue.VideoQueue(tmp_path)
    delivery = "del-bgm-1"
    music_dir = q.root / delivery / "music"
    music_dir.mkdir(parents=True)
    audio = music_dir / "soundtrack.mp3"
    audio.write_bytes(b"ID3-audio")
    seg_dir = q.directory(delivery, "G01", 0)
    (seg_dir / "expert").mkdir(parents=True)
    clip = seg_dir / "result.mp4"
    clip.write_bytes(b"mp4")
    (seg_dir / "expert" / "visual-review.json").write_text(
        json.dumps({"evidence": {"sha256": "abc"}, "visualReview": {"usableStart": 0, "usableEnd": 5, "cutAdvice": ""}}),
        encoding="utf-8",
    )
    from workbench import videobudget
    with q.db() as db:
        videobudget.register(q, db, delivery, ["G01"])
        db.execute(
            "INSERT INTO job(delivery,segment,state,round,adopted,changes,deps) VALUES(?,?,'已采用',0,?,'[]','[]')",
            (delivery, "G01", str(seg_dir.relative_to(q.data))),
        )
        db.execute(
            "INSERT INTO soundtrack(delivery,state,brief,audio) VALUES(?,'已就绪',?,?)",
            (delivery, json.dumps({"segments": ["G01"], "publish": {"title": "t"}}), str(audio.relative_to(q.data))),
        )
        row = db.execute("SELECT * FROM soundtrack WHERE delivery=?", (delivery,)).fetchone()
        productionmusic.prepare_handoff(q, db, row)

    view = q.view(delivery)
    assert view["music"]["audioReady"] is True
    assert view["music"]["listened"] is False
    assert "未试听" in view["music"]["action"]

    handoff = json.loads((q.data / view["music"]["handoff"]).read_bytes())
    assert handoff["bgmAudioReady"] is True
    assert handoff["bgmListened"] is False
    assert "未试听" in handoff["bgmStatus"]


def test_finecut_undo_last_edit_clears_blocked_state(tmp_path):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000]})
    wb, pid, delivery = env.wb, case["pid"], case["delivery"]["deliveryId"]
    q = videoqueue.VideoQueue(wb.store.root)
    handoff_dir = q.root / delivery / "finecut"
    handoff_dir.mkdir(parents=True)
    (handoff_dir / "inputs.json").write_text("{}", encoding="utf-8")
    (handoff_dir / "render.json").write_text(
        json.dumps({"state": "修改受阻", "error": "剪点超出范围", "blocked": "rev1"}, ensure_ascii=False),
        encoding="utf-8",
    )
    with q.db() as db:
        db.execute(
            "INSERT INTO soundtrack(delivery,state,brief,handoff) VALUES(?,'已就绪','{}',?)",
            (delivery, str((handoff_dir / "inputs.json").relative_to(q.data))),
        )
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO free_thread(id,project_id,title) VALUES('th1',?,'t')", (pid,))
        db.execute("INSERT INTO free_turn(id,thread_id,text,reply,provider,status,reason,attempt,input_hash,manifest_relpath) VALUES('t1','th1','坏指令','ok','codex','succeeded',NULL,'1','h','m')")
        db.execute("INSERT INTO finecut_edit(delivery,turn,edits) VALUES(?,'t1','[]')", (delivery,))
    filmedit.undo_last_edit(wb, q, delivery)
    with connect(wb.db_path) as db:
        assert filmedit.notes(db, delivery) == []
    assert filmedit.status(handoff_dir).get("state") != "修改受阻"


def test_stage_ruling_for_publish_inherits_context_without_reopening_shots_and_goals_cleaned(tmp_path):
    from test_continuous_finishing import finishing_fixture
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case["eid"]
    captured = {}

    def spy_bounded(c, kind, obj_id, instruction, material, validate, stage="plan", fallback=None):
        captured["material"] = material
        return {"action": "adopt", "reason": "核对通过"}, "hash"

    wb._continuous_bounded_json = spy_bounded
    pub_vid, _ = env.save_adopt(eid, "publish", {"title": "T", "body": "B", "tags": ["#a"]}, "pub-v1")
    pub_ver = next(v for v in env.art(eid, "publish")["versions"] if v["id"] == pub_vid)
    wb._stage_ruling(cid, "publish", pub_ver, {"blocking": []})
    material = captured["material"]
    assert material["content"] == pub_ver["content"]
    assert "publishBasis" not in material
    assert "upstream" not in material
    segments = material["adoptedContext"]["segments"]
    assert segments
    assert all(set(segment) <= {"segment", "at", "nativeBgm", "silent"} for segment in segments)
    assert "待导演选择" not in workflow.CONTINUOUS_GOALS["stress"]

    # Enhancement catalog maps 08-* to plan instead of legacy acting
    catalog = wb.enhancement_catalog()
    ch08 = [item for item in catalog if item["id"].startswith("08-")]
    if ch08:
        assert all("plan" in item["stages"] and "acting" not in item["stages"] for item in ch08)


def test_09_fix_mode_keeps_segment_and_seg2_note_targets_seg2(tmp_path):
    from test_continuous_finishing import finishing_fixture
    env, case, cid, _ = finishing_fixture(tmp_path)
    wb, eid = env.wb, case["eid"]
    old_vid = env.art(eid, "prompts")["adopted_version_id"]
    content = wb._continuous_version(old_vid)
    content["segments"]["G02"]["notes"] = "G02专属备注标记-XYZ"
    with transaction(wb.db_path) as db:
        db.execute("UPDATE version SET content=? WHERE id=?", (dumps(content), old_vid))

    # Case 1: only G02 note is quoted -> must target G02 with notes_only=True, never G01
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO impact VALUES('imp-note2',?,?,?,?,'workflow:prompts','仅影响 G02 备注','pending',?)",
            (case["pid"], eid, "workflow_change", "plan:v1", wb.clock()),
        )
    dispatched = []
    wb._continuous_prompt_revision = lambda c, v, affected, inst, *, notes_only=False: (dispatched.append((list(affected), notes_only)) or v)
    wb._continuous_prompt_checks = lambda c, v: v
    wb._continuous_adopt = lambda c, stage, v: None
    env.codex.script = [
        lambda req: dict(
            draft(req),
            kind="discussion",
            changes=[],
            directorRequest="",
            reply=json.dumps({"needsRevision": True, "reason": "修正 G02 备注", "quote": "G02专属备注标记-XYZ", "segments": []}, ensure_ascii=False),
        )
    ]
    wb._continuous_late_recheck(cid)
    assert dispatched == [(["G02"], True)]

    # Case 2: mode='fix' with empty scope segments -> must preserve G02 in task['segments']
    with transaction(wb.db_path) as db:
        db.execute("DELETE FROM impact WHERE id='imp-note2'")
        db.execute("UPDATE continuous_run SET mode='fix', scope=? WHERE id=?", (dumps([{"segments": [], "scenes": [], "needKeys": []}]), cid))
        db.execute(
            "INSERT INTO impact VALUES('imp-fix2',?,?,?,?,'workflow:prompts','交付后仅影响 G02','pending',?)",
            (case["pid"], eid, "workflow_change", "plan:v2", wb.clock()),
        )
    wb._continuous_cursor(cid, fixText="修复第2段")
    fix_tasks = []
    wb._fix_stage = lambda c, stg, task: fix_tasks.append((stg, task["segments"]))
    env.codex.script = [
        lambda req: dict(
            draft(req),
            kind="discussion",
            changes=[],
            directorRequest="",
            reply=json.dumps({"needsRevision": True, "reason": "仅影响 G02", "quote": "G02专属备注标记-XYZ", "segments": ["G02"]}, ensure_ascii=False),
        )
    ]
    wb._continuous_late_recheck(cid)
    assert fix_tasks == [("prompts", ["G02"])]


def test_06_cold_read_strips_author_notes_and_watch_purpose(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode(plan={"create": {"provider": "codex"}, "review": {"provider": "antigravity"}})
    env.adopt_story(eid)
    script_content = {
        "scenes": [{
            "id": "场01",
            "heading": "夜·店里",
            "action": "阿福推回抽屉。",
            "dialogue": "无",
            "watchPurpose": "SECRET_WATCH_INTENT_MARKER",
            "omit": "SECRET_OMIT_MARKER",
        }],
        "notes": "SECRET_AUTHOR_NOTE_MARKER",
    }
    env.save_adopt(eid, "script", script_content, "script-with-markers")
    skipped = wb.episode_view(eid)["skippedStages"].get("stress")
    if skipped:
        wb.set_optional_stage(eid, "stress", False, expected_reason=skipped)
    job = wb.create_task(eid, "stress", "审查本集剧本", command_id="stress-strip-check")
    env.drain(job["runId"])
    cold_calls = [c for c in env.ag.calls if c.purpose == "stress_cold_read"]
    assert len(cold_calls) == 1
    p = cold_calls[0].prompt
    assert "阿福推回抽屉" in p
    assert "SECRET_WATCH_INTENT_MARKER" not in p
    assert "SECRET_AUTHOR_NOTE_MARKER" not in p
    assert "SECRET_OMIT_MARKER" not in p


def test_video_review_passes_segment_focus_and_frames_to_expert(tmp_path, monkeypatch):
    from workbench import videosegment, videoreview
    from workbench.storage import file_sha256

    folder = tmp_path / "round-0"
    folder.mkdir()
    mp4 = folder / "result.mp4"
    mp4.write_bytes(b"fake-mp4-focus")
    sha = file_sha256(mp4)
    (folder / "trial.json").write_text(json.dumps({"status": "downloaded", "sha256": sha}), encoding="utf-8")
    work = folder / "expert" / "work"
    work.mkdir(parents=True)
    frame_sheet = work / "frames-1.jpg"
    frame_sheet.write_bytes(b"fake-jpg")

    root = tmp_path / "delivery-root"
    src_dir = root / "交接来源"
    src_dir.mkdir(parents=True)
    script_path = src_dir / "剧本.json"
    board_path = src_dir / "制作方案.json"
    script_path.write_text(
        json.dumps({"shootingSegments": [{"id": "G01", "action": "叉车载箱塔挡镜，抢先举高箱子"}]}),
        encoding="utf-8",
    )
    board_path.write_text(
        json.dumps(
            {
                "segments": [
                    {
                        "id": "G01",
                        "purpose": "看懂叉车载箱塔挡镜，女主人想拿箱被抢先举高",
                        "omit": "花瓶摆放和按钮细节可省略",
                    }
                ],
                "shots": [
                    {
                        "id": "S01",
                        "segment": "G01",
                        "attention": "箱塔挡住镜头与抬升转折",
                        "action": "叉车载箱塔入场并举高箱子",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (root / "manifest.json").write_text(
        json.dumps({"files": {"交接来源/剧本.json": file_sha256(script_path), "交接来源/制作方案.json": file_sha256(board_path)}}),
        encoding="utf-8",
    )

    class _ImageCapable:
        reads_images = True

    monkeypatch.setattr(videosegment, "episode_expert", lambda *a, **kw: (_ImageCapable(), {}, {}, root))
    captured_brief = {}

    def fake_visual_review(video, directory, executor, slot, connection, brief, source_images=(), receipt_name="visual-review.json"):
        captured_brief.update(brief)
        return {
            "evidence": {"sha256": sha},
            "visualReview": {
                "decision": "采用并附剪点",
                "usableStart": 0.0,
                "usableEnd": 5.0,
                "affectedShots": [],
                "localChange": "",
                "reason": "主因果清晰",
                "observations": ["0–5s 完成举高动作"],
                "stateSecond": 4.5,
            },
        }

    captured_verdict = {}

    def fake_verdict(data, delivery, role, purpose, out, prompt, schema, images=()):
        captured_verdict["prompt"] = prompt
        captured_verdict["images"] = list(images)
        return {"result": {"action": "采用", "reason": "本段目的和主因果均清楚"}}

    monkeypatch.setattr(videoreview, "visual_review", fake_visual_review)
    monkeypatch.setattr(videoreview, "media_verdict", fake_verdict)

    videosegment.review(tmp_path, "d1", "G01", folder, [], [], [])

    assert captured_brief["purpose"] == "看懂叉车载箱塔挡镜，女主人想拿箱被抢先举高"
    assert captured_brief["omit"] == "花瓶摆放和按钮细节可省略"
    assert captured_brief["shots"][0]["attention"] == "箱塔挡住镜头与抬升转折"

    assert "看懂叉车载箱塔挡镜，女主人想拿箱被抢先举高" in captured_verdict["prompt"]
    assert "花瓶摆放和按钮细节可省略" in captured_verdict["prompt"]
    assert "箱塔挡住镜头与抬升转折" in captured_verdict["prompt"]
    assert "观众会看错哪件事" in captured_verdict["prompt"]
    assert captured_verdict["images"] == [frame_sheet]


def test_visual_review_cache_tolerates_legacy_receipt_without_focus_fields(tmp_path):
    import pytest
    from workbench import videoreview
    from workbench.storage import file_sha256

    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"legacy-clip")
    sha = file_sha256(mp4)
    out = tmp_path / "expert"
    out.mkdir()

    legacy_brief = {
        "script": [{"id": "G01", "action": "叉车入场"}],
        "shots": [{"id": "S01", "action": "叉车入场", "reaction": None, "continuity": None, "sound": None}],
    }
    saved = {
        "evidence": {"sha256": sha, "expert": {"model": "m"}, "brief": legacy_brief},
        "visualReview": {"decision": "采用", "usableStart": 0, "usableEnd": 5, "reason": "ok"},
    }
    (out / "independent-review.json").write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")

    class _ImageCapable:
        reads_images = True

    upgraded_brief = {
        "script": [{"id": "G01", "action": "叉车入场"}],
        "purpose": "看懂叉车入场",
        "omit": "花瓶可省略",
        "shots": [{"id": "S01", "attention": "看箱塔", "action": "叉车入场", "reaction": None, "continuity": None, "sound": None}],
    }
    got = videoreview.visual_review(
        mp4, out, _ImageCapable(), {"model": "m"}, {}, upgraded_brief, receipt_name="independent-review.json"
    )
    assert got == saved

    changed_brief = dict(upgraded_brief, shots=[dict(upgraded_brief["shots"][0], action="完全不同的动作")])
    with pytest.raises(ValueError, match="已有评审对应其他输入"):
        videoreview.visual_review(
            mp4, out, _ImageCapable(), {"model": "m"}, {}, changed_brief, receipt_name="independent-review.json"
        )


def test_expert_narrowed_rework_shots_override_independent_review(tmp_path, monkeypatch):
    from workbench import videosegment, videoreview
    from workbench.storage import file_sha256

    folder = tmp_path / "round-1"
    folder.mkdir()
    mp4 = folder / "result.mp4"
    mp4.write_bytes(b"fake-mp4-narrow")
    sha = file_sha256(mp4)
    (folder / "trial.json").write_text(json.dumps({"status": "downloaded", "sha256": sha}), encoding="utf-8")

    root = tmp_path / "delivery-root"
    src_dir = root / "交接来源"
    src_dir.mkdir(parents=True)
    script_path = src_dir / "剧本.json"
    board_path = src_dir / "制作方案.json"
    script_path.write_text(
        json.dumps({"shootingSegments": [{"id": "SEG02", "action": "抽箱与救稳"}]}),
        encoding="utf-8",
    )
    board_path.write_text(
        json.dumps(
            {
                "segments": [{"id": "SEG02", "purpose": "抽箱失衡后救稳并埋下松刹破绽"}],
                "shots": [
                    {"id": f"S02-0{i}", "segment": "SEG02", "action": f"动作{i}"}
                    for i in range(1, 7)
                ],
            }
        ),
        encoding="utf-8",
    )
    (root / "manifest.json").write_text(
        json.dumps({"files": {"交接来源/剧本.json": file_sha256(script_path), "交接来源/制作方案.json": file_sha256(board_path)}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(videosegment, "episode_expert", lambda *a, **kw: (None, {}, {}, root))
    monkeypatch.setattr(
        videoreview,
        "visual_review",
        lambda *a, **kw: {
            "evidence": {"sha256": sha},
            "visualReview": {
                "decision": "局部返工",
                "usableStart": 0.0,
                "usableEnd": 7.0,
                "affectedShots": [4, 5, 6],
                "localChange": "替换S02-04至06，补踩实左制动、顶箱靠柱和松刹",
                "reason": "04未看清踩实制动，05缺顶箱靠柱，06缺松刹",
                "observations": [],
                "stateSecond": None,
            },
        },
    )
    monkeypatch.setattr(
        videoreview,
        "media_verdict",
        lambda *a, **kw: {
            "result": {
                "action": "局部返工",
                "reason": "01至04可保留，不必为踩实制动细节重拍04，仅返工05、06。",
                "affectedShots": [5, 6],
                "localChange": "仅补拍S02-05顶层鱼干箱偏右斜靠右立柱，以及S02-06得意甩尾后松开左制动踏板。",
            }
        },
    )

    final = videosegment.review(tmp_path, "d1", "SEG02", folder, [], [], [])
    assert final["visualReview"]["decision"] == "局部返工"
    assert final["visualReview"]["affectedShots"] == [5, 6]
    assert final["visualReview"]["localChange"] == "[Shot 5] [Shot 6] 仅补拍S02-05顶层鱼干箱偏右斜靠右立柱，以及S02-06得意甩尾后松开左制动踏板。"
    assert "[Shot 4]" not in final["visualReview"]["localChange"]
    assert final["independentReview"]["affectedShots"] == [4, 5, 6]


def test_expert_can_reject_rework_and_override_usable_window(tmp_path, monkeypatch):
    from workbench import videosegment, videoreview
    from workbench.storage import file_sha256

    folder = tmp_path / "round-2"
    folder.mkdir()
    mp4 = folder / "result.mp4"
    mp4.write_bytes(b"fake-mp4-reject-rework")
    sha = file_sha256(mp4)
    (folder / "trial.json").write_text(json.dumps({"status": "downloaded", "sha256": sha}), encoding="utf-8")

    root = tmp_path / "delivery-root"
    src_dir = root / "交接来源"
    src_dir.mkdir(parents=True)
    script_path = src_dir / "剧本.json"
    board_path = src_dir / "制作方案.json"
    script_path.write_text(
        json.dumps({"shootingSegments": [{"id": "SEG02", "action": "抽箱与救稳"}]}),
        encoding="utf-8",
    )
    board_path.write_text(
        json.dumps(
            {
                "segments": [{"id": "SEG02", "purpose": "抽箱失衡后救稳"}],
                "shots": [{"id": "S02-01", "segment": "SEG02", "action": "抽箱与救稳"}],
            }
        ),
        encoding="utf-8",
    )
    (root / "manifest.json").write_text(
        json.dumps({"files": {"交接来源/剧本.json": file_sha256(script_path), "交接来源/制作方案.json": file_sha256(board_path)}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(videosegment, "episode_expert", lambda *a, **kw: (None, {}, {}, root))
    monkeypatch.setattr(
        videoreview,
        "visual_review",
        lambda *a, **kw: {
            "evidence": {"sha256": sha},
            "media": {"format": {"duration": "13.5"}},
            "visualReview": {
                "decision": "局部返工",
                "join": "关键承接失败",
                "usableStart": 0.0,
                "usableEnd": 0.0,
                "affectedShots": [1],
                "localChange": "重拍微观踏板回弹",
                "reason": "未看清踏板回弹",
                "cutAdvice": "",
                "observations": [],
                "stateSecond": None,
            },
        },
    )
    captured = {}

    def fake_verdict(data, delivery, role, purpose, out, prompt, schema, images=()):
        captured["options"] = schema["properties"]["action"]["enum"]
        captured["prompt"] = prompt
        return {
            "result": {
                "action": "采用并附剪点",
                "reason": "主因果已成立，避免整段重抽把已拍好镜头抽坏，拒绝返工并整段交精剪。",
                "affectedShots": [],
                "localChange": "",
                "usableStart": 0.0,
                "usableEnd": 13.5,
                "cutAdvice": "整段保留，精剪收紧入点即可。",
            }
        }

    monkeypatch.setattr(videoreview, "media_verdict", fake_verdict)
    final = videosegment.review(tmp_path, "d1", "SEG02", folder, [], [], [])

    assert set(captured["options"]) == {"采用", "采用并附剪点", "局部返工"}
    assert "有权直接否定独立评审" in captured["prompt"]
    assert "整段重新抽卡生成" in captured["prompt"]
    assert "剩余 1 次返工名额" in captured["prompt"]

    vr = final["visualReview"]
    assert vr["decision"] == "采用并附剪点"
    assert vr["usableStart"] == 0.0
    assert vr["usableEnd"] == 13.5
    assert vr["join"] == "调整剪点可用"
    assert vr["affectedShots"] == []
    assert vr["localChange"] == ""
    assert vr["cutAdvice"] == "整段保留，精剪收紧入点即可。"


def test_finecut_decision_gives_expert_frames_and_override_authority(tmp_path, monkeypatch):
    from workbench import videoreview, videosegment
    from workbench.storage import file_sha256

    movie = tmp_path / "movie.mp4"
    movie.write_bytes(b"fake-movie")
    folder = tmp_path / "verify"
    folder.mkdir()
    sheet = folder / "frames-1.jpg"
    sheet.write_bytes(b"fake-sheet")
    (folder / "frames.json").write_text(
        json.dumps({"video": file_sha256(movie), "media": {"format": {"duration": "30"}}, "times": [0.0], "images": ["frames-1.jpg"]}),
        encoding="utf-8",
    )

    class _ImageCapable:
        reads_images = True

    monkeypatch.setattr(videosegment, "episode_expert", lambda *a, **kw: (_ImageCapable(), {}, {}, tmp_path))
    captured = {}

    def fake_verdict(data, delivery, role, purpose, out, prompt, schema, images=()):
        if purpose == "finecut_review":
            return {"result": {"action": "revise", "reason": "独审认为第 12 秒过渡略快"}}
        captured["prompt"] = prompt
        captured["images"] = list(images)
        return {"result": {"action": "adopt", "reason": "对照画面节奏成立，拒绝独审过严返修，直接交片"}}

    monkeypatch.setattr(videoreview, "media_verdict", fake_verdict)
    out = videoreview.verify_movie(tmp_path, "d1", movie, folder, {"script": "测试剧本"})
    assert out["decision"]["action"] == "adopt"
    assert "有权直接否定独立评审" in captured["prompt"]
    assert captured["images"] == [sheet]


def test_finecut_final_round_delivers_current_movie_instead_of_blocking(tmp_path, monkeypatch):
    from workbench import videoreview, videosegment
    from workbench.storage import file_sha256

    movie = tmp_path / "movie2.mp4"
    movie.write_bytes(b"fake-movie-final-round")
    folder = tmp_path / "verify2"
    folder.mkdir()
    sheet = folder / "frames-1.jpg"
    sheet.write_bytes(b"fake-sheet")
    (folder / "frames.json").write_text(
        json.dumps({"video": file_sha256(movie), "media": {"format": {"duration": "60"}}, "times": [0.0], "images": ["frames-1.jpg"]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(videosegment, "episode_expert", lambda *a, **kw: (None, {}, {}, tmp_path))
    prompts = {}

    def fake_verdict(data, delivery, role, purpose, out, prompt, schema, images=()):
        prompts[purpose] = prompt
        if purpose == "finecut_review":
            return {"result": {"action": "revise", "reason": "建议压缩中段停留"}}
        return {"result": {"action": "revise", "reason": "可再压缩 16–18 秒重复停留"}}

    monkeypatch.setattr(videoreview, "media_verdict", fake_verdict)
    out = videoreview.verify_movie(
        tmp_path, "d1", movie, folder, {"script": "测试剧本", "protectedDialogue": ["SEG01"]}, final_round=True
    )
    assert "SEG01" in prompts["finecut_review"] and "保留整段原速原声" in prompts["finecut_review"]
    assert "SEG01" in prompts["finecut_decision"] and "最后一次复核" in prompts["finecut_decision"]
    assert out["decision"]["action"] == "adopt"
    assert out["decision"]["limitAdopted"] is True
    assert "已达自动精剪返修上限" in out["decision"]["reason"]
    assert "可再压缩 16–18 秒重复停留" in out["decision"]["reason"]


def test_image_review_expert_can_reject_repair_on_critical_item(tmp_path):
    from helpers import Env

    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode(plan={"create": {"provider": "codex"}, "review": {"provider": "codex"}, "expert": {"provider": "codex"}})
    wb.set_cooperation_mode(eid, "expert", "advanced")
    env.codex.script = []
    orig = env.codex.start

    def custom_start(req):
        if req.purpose == "image_assess" and "只有 blocked" in req.prompt:
            import re
            ids = [m[1] for img in req.images if (m := re.search(r"候选-([a-f0-9-]+)", img.name))]
            from workbench.executors.fake import draft
            from workbench.executors.base import ExecOutcome
            return ExecOutcome(
                ok=True,
                structured=dict(
                    draft(req),
                    kind="discussion",
                    changes=[],
                    directorRequest="",
                    reply=json.dumps([dict(versionId=i, verdict="blocked", defect="独审挑刺：背景轻微偏暗") for i in ids], ensure_ascii=False),
                ),
            )
        if "reply 按每个 versionId" in req.prompt:
            from workbench.executors.fake import draft, sections
            from workbench.executors.base import ExecOutcome
            rows = json.loads(sections(req.prompt)["judgment_materials"])['assessments']
            decisions = {r["versionId"]: dict(action="use", reason="经专家独立评定背景偏暗不影响识别，拒绝修图直接采用") for r in rows}
            return ExecOutcome(
                ok=True,
                structured=dict(draft(req), kind="discussion", changes=[], directorRequest="", reply=json.dumps(decisions, ensure_ascii=False)),
            )
        return orig(req)

    env.codex.start = custom_start
    value = wb.start_continuous(eid, target_stage="delivery", command_id="expert-override-image")
    assert value["state"] == "done", value["reason"]
    review_state = value["cursor"].get("episodeImageReview") or {}
    assert review_state.get("fixes") == {}
