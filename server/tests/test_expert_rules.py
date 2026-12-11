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


def historical_pause(env, eid, cid, ref):
    with transaction(env.wb.db_path) as db:
        item = expertrules.register(db, eid, "stress", "report", ref, "06 报告", number=9, cid=cid)
        db.execute("UPDATE expert_rule_item SET action='pause',reason='项目授权暂停，需导演核对' WHERE id=?",
                   (item['id'],))
    with pytest.raises(Halt):
        env.wb._expert_rule_stop(cid, item)
    return item['id']


def test_stop_restart_release_and_next_edition(tmp_path, monkeypatch):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    wb._expert_rule_result(cid, "stress", "report", "a", "06 报告", number=8)
    ident = historical_pause(env, eid, cid, "b")
    stopped = wb._continuous_record(cid)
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
    wb._expert_rule_result(cid, "stress", "report", "c", "06 报告", number=10)
    assert not any(req.purpose == "expert_rule" for req in env.codex.calls)
    with env.db() as db:
        assert expertrules.context(db, eid, "stress")["releasedEditions"][0]["ref"] == "b"


def test_only_obsolete_version_pause_resumes_once(tmp_path):
    env, eid = make_expert(tmp_path)
    wb = env.wb
    cid = run_record(env, eid)
    ident = historical_pause(env, eid, cid, "v9")
    with transaction(wb.db_path) as db:
        reason = "版号已达 R09 暂停线（未经导演放行，系统强制暂停），等待导演放行"
        db.execute("UPDATE expert_rule_item SET reason=? WHERE id=?", (reason, ident))
        item = db.execute("SELECT * FROM expert_rule_item WHERE id=?", (ident,)).fetchone()
        db.execute("UPDATE continuous_run SET reason=? WHERE id=?", (expertrules.stop_message(item), cid))
    assert wb.restart_continuous_runs() == [cid]
    assert wb.restart_continuous_runs() == []
    assert wb._continuous_record(cid)["state"] == "running"
    assert not any(req.purpose == "expert_rule" for req in env.codex.calls)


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


def test_third_prompt_reuses_original_confirmation_and_budget(tmp_path, monkeypatch):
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
    for _ in range(2):
        with pytest.raises(h3rework.WriterRevisionError):
            h3rework.confirmed_rework(*args)
    expected = ORIGINAL.replace(EDIT["before"], EDIT["after"] + " Pass 3.")
    assert h3rework.confirmed_rework(*args) == expected
    assert h3rework.confirmed_rework(*args) == expected
    status = queue.view("film")
    assert not status["paused"] and len(seen) == 2
    assert status["editions"]["film:G01:round-1:prompt"] == "R03"
    assert status["budget"] == before and not (out / "trial.json").exists()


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
    historical_pause(env, eid, cid, "current")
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
    historical_pause(env, eid, cid, "r9")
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


@pytest.mark.parametrize("restart", [False, True])
def test_third_decoded_movie_releases_once_after_bad_encoding(tmp_path, monkeypatch, restart):
    import subprocess
    from workbench import videoreview
    from workbench.effectiveversions import cut_edition

    folder = tmp_path / "review"
    context = dict(cutRevision="round-1")
    calls = []

    def verdict(data, delivery, role, purpose, *args, **kwargs):
        calls.append(purpose)
        return dict(result=dict(action="pass" if role == "review" else "adopt", reason="已核实"))

    monkeypatch.setattr(videoreview, "media_verdict", verdict)
    monkeypatch.setattr(videosegment, "episode_expert", lambda *args: (None, {}, {}, tmp_path))
    for n in (1, 2, 3):
        assert cut_edition(tmp_path, "round-1", "plan", str(n)) == n
        if n == 3:
            broken = tmp_path / "broken.mp4"
            broken.write_bytes(b"not a video")
            with pytest.raises(subprocess.CalledProcessError):
                videoreview.verify_movie(tmp_path, "film", broken, folder, context)
            ledger = json.loads((tmp_path / "effective-cuts.json").read_bytes())
            assert len(ledger["movie"]) == 2 and len(ledger["plan"]) == 3
        path = tmp_path / f"{n}.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color=c=0x00{n}000:s=64x64:r=12:d=1", str(path)], check=True)
        if restart:
            folder = tmp_path / f"review-{n}"
        result = videoreview.verify_movie(tmp_path, "film", path, folder, context)
        assert result["decision"]["action"] == "adopt"
        assert len(calls) == 2 * min(2, n)
    assert result["effectiveCount"] == 3
    assert videoreview.verify_movie(tmp_path, "film", path, folder, context) == result
    assert calls == ["finecut_review", "finecut_decision"] * 2
    assert cut_edition(tmp_path, "director-edit", "plan", "3") == 1


def test_incomplete_save_preserves_effective_round(tmp_path):
    from workbench.effectiveversions import manuscripts
    env = Env(tmp_path)
    _, eid = env.new_episode()
    vid = env.adopt_story(eid)
    art = env.art(eid, 'story')
    with env.db() as db:
        original = manuscripts(env.wb, db, art)
    assert original[1] == [vid]
    for i, patch in enumerate(({'synopsis': ''}, {})):
        env.wb.save_manual(art['id'], vid, patch, f'draft-{i}')
        with env.db() as db:
            assert manuscripts(env.wb, db, art) == original


@pytest.mark.parametrize("recover", [False, True])
def test_corrupted_board_retrieves_original_only(tmp_path, monkeypatch, recover):
    from workbench.images import ImageOutcome, png_bytes
    from test_continuous_finishing import finishing_fixture
    env, case, old, _ = finishing_fixture(tmp_path, scoped=True)
    wb, eid = env.wb, case['eid']
    case['plan']['segments'][0]['strategy'] = 'grid'
    plan, _ = env.save_adopt(eid, 'plan', case['plan'], 'board')
    wb._continuous_update(old, state='failed')
    cid = run_record(env, eid)
    sent, queried = [], []
    def submit(req):
        sent.append(req['local_request_id'])
        return ImageOutcome('succeeded', b'broken', 'original')
    def inspect(key):
        queried.append(key)
        return ImageOutcome('succeeded', png_bytes(864,1536) if recover else b'broken', 'original')
    monkeypatch.setattr(env.images, 'submit', submit)
    monkeypatch.setattr(env.images, 'inspect', inspect)
    if recover:
        assert wb._grid_artwork(cid, eid, plan)['G01']['versionId']
    else:
        for _ in range(2):
            with pytest.raises(Halt):
                wb._grid_artwork(cid, eid, plan)
        assert wb._continuous_record(cid)['state'] == 'failed'
        assert env.art(eid,'plan')['adopted_version_id'] == plan
    assert queried == sent and len(sent) == 1


def test_movie_delivery_spec_precedes_registration(tmp_path, monkeypatch):
    import subprocess
    from workbench import videoreview
    movie = tmp_path / 'silent.mp4'
    subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-f','lavfi','-i',
                    'color=s=64x64:r=12:d=1', str(movie)], check=True)
    monkeypatch.setattr(videoreview, 'media_verdict', lambda *a,**kw: pytest.fail('不应创作复审'))
    for spec, error in [({'minFinalSeconds':60},'片长'), ({'requireAudio':True},'音轨')]:
        with pytest.raises(ValueError, match=error):
            videoreview.verify_movie(tmp_path, 'film', movie, tmp_path/'review', dict(cutRevision='r1',**spec))
        assert not (tmp_path/'effective-cuts.json').exists()
