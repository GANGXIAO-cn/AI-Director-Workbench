"""Isolated checks of real orchestration and persisted edition-scoped production decisions."""
import json

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_h3rework import ORIGINAL, EDIT, prior_submission, frozen_board
from workbench import expertrules, h3rework, videosegment
from workbench.cloudtask import PollInterrupted
from workbench.continuous import Halt
from workbench.db import transaction
from workbench.errors import Conflict
from workbench.executors.base import ExecOutcome
from workbench.videoqueue import VideoQueue


def make_expert(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    env.wb.set_cooperation_mode(eid, "expert", "advanced")
    env.wb.save_episode_expert(eid, "codex", command_id="select-expert")
    return env, eid


def delivery(env, eid, did, segments=("G01",), scope="full", publish="publication"):
    folder = env.wb.store.root / did
    folder.mkdir()
    (folder / "manifest.json").write_text('{"files":{}}')
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO delivery VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                did,
                eid,
                scope,
                json.dumps(segments),
                "digest",
                did,
                "deliverable",
                json.dumps(dict(publish=publish)),
                did,
                0,
            ),
        )


def test_stop_restart_release_and_next_edition(tmp_path, monkeypatch):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    calls = []

    def expert(req):
        facts = json.loads(req.prompt.split("\n", 1)[1])
        assert facts["rule"] == expertrules.rule_text() and facts["episode"]["display_code"] == "E01"
        calls.append(facts)
        return dict(action="continue" if len(calls) == 1 else "pause", reason="请导演核对当前报告")

    env.codex.rule_verdict = expert
    wb._expert_rule_result(cid, "stress", "report", "a", "06 报告", number=8)
    with pytest.raises(Halt):
        wb._expert_rule_result(cid, "stress", "report", "b", "06 报告", number=9)
    stopped = wb._continuous_record(cid)
    ident = stopped["cursor"]["expertRuleHold"]
    assert stopped["state"] == "paused" and "R09" in stopped["reason"]
    delivery(env, eid, "film")
    queue = VideoQueue(wb.store.root)
    with pytest.raises(PollInterrupted):
        queue.check_dispatch("film")
    assert cid not in wb.restart_continuous_runs()
    with pytest.raises(Conflict):
        wb.resume_continuous(cid, "stale", expected_hold="wrong")
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_record)
    wb.resume_continuous(cid, "release", expected_hold=ident)
    wb._expert_rule_result(cid, "stress", "report", "b", "06 报告", number=9)
    queue.check_dispatch("film")
    with pytest.raises(Halt):
        wb._expert_rule_result(cid, "stress", "report", "c", "06 报告", number=10)
    assert [f["current"]["version"] for f in calls] == ["R08", "R09", "R10"]
    assert calls[-1]["releasedEditions"][0]["ref"] == "b"


def test_r09_hard_enforces_pause_even_if_model_returns_continue(tmp_path):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    env.codex.rule_verdict = lambda req: dict(action="continue", reason="模型误判继续")
    with pytest.raises(Halt):
        wb._expert_rule_result(cid, "stress", "report", "v9", "06 报告", number=9)
    stopped = wb._continuous_record(cid)
    assert stopped["state"] == "paused" and "R09" in stopped["reason"]


def test_same_edition_and_independent_delivery_ranges(tmp_path):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    aid = env.art(eid, "story")["id"]
    with transaction(wb.db_path) as db:
        first = wb._new_version(db, aid, None, "manual", {"notes": "故事"})
        merged = wb._new_version(db, aid, first, "manual", {"notes": "整理"}, same_edition=True)
        new = wb._new_version(db, aid, merged, "manual", {"notes": "新故事"})
        assert [wb._display_no(db, v) for v in (first, merged, new)] == [1, 1, 2]
    assert [v["display_no"] for v in env.art(eid, "story")["versions"]] == [1, 1, 2]
    for n in range(1, 10):
        did = f"trial-{n}"
        delivery(env, eid, did, [f"G{n:02}"], "trial")
        assert wb.delivery_view(did)["revision"] == 1
    for did, scope, segments, pub, no in [
        ("two", "trial", ["G01", "G02"], None, 1),
        ("reversed", "trial", ["G02", "G01"], None, 2),
        ("handoff", "full", ["G01"], None, 1),
        ("full", "full", ["G01"], "p", 1),
    ]:
        delivery(env, eid, did, segments, scope, pub)
        assert wb.delivery_view(did)["revision"] == no


def test_prompt_ninth_candidate_uses_original_confirmation_and_budget(tmp_path, monkeypatch):
    env, eid = make_expert(tmp_path)
    delivery(env, eid, "film")
    data = env.wb.store.root
    queue = VideoQueue(data)
    from workbench import videobudget

    with queue.db() as db:
        videobudget.register(queue, db, "film", ["G01"])
        assert not videobudget.reserve(db, "film", "G01", 0)
        videobudget.mark(db, "film", "G01", 0, "success")
        assert not videobudget.reserve(db, "film", "G01", 1)
    before = queue.view("film")["budget"]
    assert before["counts"] == {"G01": 1} and before["reworkUsed"] == 0 and before["reserved"] == 1
    out = data / "case" / "round-1"
    out.mkdir(parents=True)
    prior_submission(out.parent / "round-0", ORIGINAL)
    frozen_board(tmp_path, monkeypatch, [dict(id=str(i), segment="G01", order=i) for i in (1, 2)])
    seen = []

    def start(req):
        if req.purpose == "revise":
            # Each actual edition edits the preceding candidate; technical retries keep their edition.
            n = min(len(seen), 8)
            old = EDIT["before"] if n == 0 else EDIT["after"] + f" Pass {n}."
            new = EDIT["after"] + f" Pass {n+1}."
            return ExecOutcome(ok=True, structured=dict(edits=[dict(EDIT, before=old, after=new)]))
        assert req.purpose == "prompt_confirmation"
        seen.append(req.prompt)
        if len(seen) <= 8:
            return ExecOutcome(ok=True, structured=dict(action="退回补修", reason=f"请落实动作 {len(seen)}"))
        action = "按版号暂停" if len(seen) == 9 else "确认提交"
        return ExecOutcome(ok=True, structured=dict(action=action, reason="核对当前词稿"))

    monkeypatch.setattr(env.codex, "start", start)
    args = (data, "film", "G01", out, "[Shot 2] 请修正动作", [])
    for _ in range(8):
        with pytest.raises(h3rework.WriterRevisionError):
            h3rework.confirmed_rework(*args)
    with pytest.raises(PollInterrupted):
        h3rework.confirmed_rework(*args)
    with pytest.raises(PollInterrupted):
        h3rework.confirmed_rework(*args)
    status = queue.view("film")
    assert status["paused"] and "R09" in status["expertRuleHold"]["message"]
    assert status["budget"] == before and status["editions"]["film:G01:round-1:prompt"] == "R09"
    assert len(seen) == 9 and expertrules.SECTION in seen[-1] and "R09" in seen[-1]
    queue.pause("film", False, status["expertRuleHold"]["id"])
    assert h3rework.confirmed_rework(*args) == ORIGINAL.replace(EDIT["before"], EDIT["after"] + " Pass 9.")
    assert "导演已明确放行当前这版" in seen[-1]
    assert queue.view("film")["budget"] == before and not (out / "trial.json").exists()


def test_finecut_folder_rotation_preserves_actual_revisions(tmp_path):
    env, eid = make_expert(tmp_path)
    delivery(env, eid, "cut")
    data = env.wb.store.root
    folder = data / "video-production" / "cut" / "finecut"
    folder.mkdir(parents=True)
    for n in range(1, 8):
        assert expertrules.register_media(data, "cut", "finecut", "movie", f"hash-{n}", "成片")["number"] == n
    folder.rename(folder.with_name("finecut-before-import"))
    assert expertrules.register_media(data, "cut", "finecut", "movie", "hash-7", "成片")["number"] == 7
    assert expertrules.register_media(data, "cut", "finecut", "movie", "hash-8", "成片")["number"] == 8


def test_five_planned_references_reuse_originals_on_resume(tmp_path, monkeypatch):
    from test_reference_corrections import catalog_fixture

    env, eid, items, _ = catalog_fixture(tmp_path, monkeypatch)
    wb = env.wb
    pid = env.art(eid, "asset_design")["project_id"]
    keys = ["door", "cone", "garden", "path"]
    extra = [dict(id=k, kind="prop", title=k, description="使用指定原图", imagePrompt="旧稿提示词") for k in keys]
    env.save_adopt(eid, "asset_design", dict(strategy="lightweight", assets=items + extra), "five-needs")
    expected = {}
    for index, key in enumerate(keys):
        need = wb._need(eid, key)
        ref = env.image(pid, eid, key, "prop", rgb=(index + 1, 8, 32))["versionId"]
        with transaction(wb.db_path) as db:
            db.execute("INSERT INTO asset_need_candidate VALUES(?,?)", (need["id"], ref))
        wb.set_asset_need(eid, key, need["revision"], "reuse", "specified-" + key, version_id=ref)
        expected[key] = ref
    expected["pillow"] = wb.use_project_product(eid, "P1", "catalog")["versionId"]
    cid = run_record(env, eid)
    for _ in range(2):
        for key, ref in expected.items():
            assert wb._image_need_round(cid, wb._need(eid, key)) is None
            assert wb._need(eid, key)["adopted_version_id"] == ref
    assert wb.episode_batches(eid) == [] and env.images.sent == 0


def test_library_check_requires_completed_verdict(tmp_path, monkeypatch):
    from test_continuous_images import fixture
    from workbench.continuous_images import MaterialWait

    env, eid, vid = fixture(tmp_path)
    wb = env.wb
    wb.save_episode_expert(eid, "codex")
    pid = env.art(eid, "asset_design")["project_id"]
    with transaction(wb.db_path) as db:
        db.execute(
            "INSERT INTO library_entry(id,project_id,asset_version_id,usage,status,created_at) VALUES(?,?,?,?,'approved',?)",
            ("library-prop", pid, vid, "可选道具", wb.clock()),
        )
    cid = run_record(env, eid)
    need = wb.asset_worksheet(eid)["rows"][0]
    env.codex.script = [
        lambda r: ExecOutcome(ok=False, diagnostic="隔离断线"),
        lambda r: dict(ids=["unknown"], reason="未知项"),
        lambda r: dict(ids=[], reason="此图不适用"),
    ]
    for _ in range(2):
        with pytest.raises(MaterialWait):
            wb._image_library_candidates(cid, need)
        assert not wb._image_state(cid, need["need_key"]).get("libraryChecked") and env.images.sent == 0
    wb._image_library_candidates(cid, need)
    assert wb._image_state(cid, need["need_key"])["libraryChecked"]


def test_one_slot_does_not_drop_either_candidate_by_list_order():
    from workbench.worksheetrefs import exact_selection

    a, b = ({"key": key, "shots": ["S1"]} for key in ["door", "cone"])
    seg = dict(segment="G1", limit=1, shots=[dict(id="S1", propStates={"door": "开", "cone": "立"})])
    for offered in ([a, b], [b, a]):
        assert exact_selection([dict(seg, candidates=offered)]) == {}
    assert exact_selection([dict(seg, candidates=[b])]) == dict(segments={"G1": [dict(key="cone", shots=["S1"])]})


def test_scene_binding_waits_for_valid_second_choice(tmp_path, monkeypatch):
    from test_continuous_finishing import finishing_fixture
    from test_image_assess import reply
    from workbench import imagechoices

    env, case, cid, _ = finishing_fixture(tmp_path)
    wb = env.wb
    eid = case["eid"]
    wb.save_episode_expert(eid, "codex")
    art = wb._continuous_art(eid, "plan")
    plan = case["plan"]
    for shot in plan["shots"]:
        shot.pop("startAssetId", None)
        shot.pop("endAssetId", None)
        shot["origin"] = {"scene": "lobby"}
    images = [case["img"]["versionId"], env.image(case["pid"], eid, "后门厅", "scene")["versionId"]]
    monkeypatch.setattr(wb, "_continuous_version", lambda _: plan)
    monkeypatch.setattr(wb, "cast_matrix", lambda _: dict(rows=[]))
    monkeypatch.setattr(
        wb,
        "asset_worksheet",
        lambda _: dict(
            rows=[
                dict(kind="scene", adopted_version_id=vid, title="门厅", description="参考", scene_ids=["lobby"])
                for vid in images
            ]
        ),
    )
    monkeypatch.setattr(imagechoices, "requirements", lambda *_: [])
    monkeypatch.setattr(wb, "_continuous_art", lambda *_: art)
    bound = []
    monkeypatch.setattr(wb, "_continuous_bind", lambda _, vid, *args: bound.append(vid))

    def corrected(req):
        assert not bound and "每个待选图段" in req.prompt
        return reply(
            dict(
                selections=[dict(segment=s["id"], versionId=images[1], reason="后门厅符合本段") for s in plan["segments"]]
            )
        )(req)

    env.codex.script = [reply(dict(selections=[])), corrected]
    wb._continuous_empty_scene_bindings(cid)
    assert bound == [images[1]] * len(plan["segments"])


def test_director_message_refers_to_displayed_stop_only(tmp_path, monkeypatch):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    env.codex.rule_verdict = lambda req: dict(action="pause", reason="等待导演核对")
    with pytest.raises(Halt):
        wb._expert_rule_result(cid, "stress", "report", "current", "06 报告", number=9)
    held = wb._continuous_record(cid)["cursor"]["expertRuleHold"]
    with pytest.raises(Conflict):
        wb.expert_release_instruction(eid, "previous", "可以继续")
    question = "如果我同意，是从这里继续吗？"
    approval = "这个报告我已经看过，就从这份继续做。"

    def understand(req):
        assert req.purpose == "director_release" and expertrules.SECTION in req.prompt
        facts = json.loads(req.prompt.split("\n", 1)[1])
        assert facts["stopped"]["version"] == "R09"
        return ExecOutcome(ok=True, structured=dict(release=facts["directorMessage"] == approval))

    monkeypatch.setattr(env.codex, "start", understand)
    assert not wb.expert_release_instruction(eid, held, question)["release"]
    assert wb.expert_release_instruction(eid, held, approval)["release"]
    monkeypatch.setattr(wb, "_advance_continuous", wb._continuous_record)
    wb.resume_continuous(cid, "explicit-release", expected_hold=held, release_text=approval)
    with env.db() as db:
        record = expertrules.context(db, eid, "stress")["releasedEditions"][0]
        assert record["instruction"] == approval and record["number"] == 9 and record["released_at"]


def test_restarted_queue_receives_inflight_clip_during_hold_without_new_work(tmp_path, monkeypatch):
    from test_videoqueue import account, body
    from workbench import videoplan

    env, eid = make_expert(tmp_path)
    delivery(env, eid, "film")
    queue = VideoQueue(env.wb.store.root)
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"A": [], "B": []}, None))
    account(queue, "fixture", 2)
    queue.enqueue_batch("film", [body("A"), body("B")])
    queue.set_workflow("h3", "874532")
    with queue.db() as db:
        db.execute("UPDATE job SET state='生成中',account='fixture' WHERE delivery='film' AND segment='A'")
    folder = queue.directory("film", "A", 0)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "trial.json").write_text('{"task":"already-submitted","status":"submitted"}')
    cid = run_record(env, eid)
    env.codex.rule_verdict = lambda req: dict(action="pause", reason="等待导演")
    with pytest.raises(Halt):
        env.wb._expert_rule_result(cid, "stress", "report", "r9", "06 报告", number=9)
    received = []

    def receive(did, sid, out, *args):
        received.append((did, sid))
        (out / "result.mp4").write_bytes(b"isolated already-returned clip")

    monkeypatch.setattr(videosegment, "receive_existing", receive)
    monkeypatch.setattr(videosegment, "prepare", lambda *args: pytest.fail("不能新派选帧或返工词稿"))
    queue.dispatch()
    for thread in queue.running.values():
        thread.join(3)
    queue.dispatch()
    with queue.db() as db:
        states = dict(db.execute("SELECT segment,state FROM job WHERE delivery=?", ("film",)))
    assert received == [("film", "A")] and states == {"A": "审片中", "B": "排队中"}
    assert not queue.running and expertrules.media_hold(queue.data, "film")
