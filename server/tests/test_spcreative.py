"""Private metadata must never drive the production workflow or require a live publisher."""
from io import BytesIO
import json
from zipfile import ZipFile

import pytest

from helpers import Env
from test_externalfilm import client_for, movie, upload
from test_social_publisher import bound_env, package_fixture
from workbench import remake_compare, spcreative, spexport
from workbench.db import dumps
from workbench.executors.base import ExecOutcome
from workbench.storage import sha256_bytes
from workbench.stressrepairs import adopted

CARD = dict(form="短篇", label="局面失控", mechanism="补救引起连锁反应", basis="越擦地越滑", summary="值班时忙着补救")
CHANGED = dict(CARD, label="主动改造", mechanism="改造柜台", basis="加上自动锁")


def reply_with_card(env, monkeypatch, card=CARD):
    requests = []
    for executor in env.wb.executors.values():
        def run(req, original=executor.start):
            out = original(req)
            if spcreative.INSTRUCTION in req.prompt:
                requests.append(req)
                if out.structured.get("kind") == "discussion":
                    value = json.loads(out.structured["reply"])
                    if isinstance(value, list):
                        value[0]["creative"] = CHANGED
                    else:
                        value["creative"] = card
                    out.structured["reply"] = dumps(value)
                else:
                    out.structured["creative"] = card
            return out
        monkeypatch.setattr(executor, "start", run)
    return requests


@pytest.mark.parametrize("skip,card", [(False, CARD), (True, CARD), (False, {"label":"猜测"})])
def test_expert_only_at_final_decision(tmp_path, monkeypatch, skip, card):
    env = Env(tmp_path)
    pid, eid = env.new_episode(config="puggy")
    if skip:
        env.wb.set_optional_stage(eid, "stress", True, "只做剧本独审")
    requests = reply_with_card(env, monkeypatch, card)
    result = env.wb.start_continuous(eid, command_id="baseline")
    assert result["state"] == "done", result["reason"]
    req, = requests
    manifest = env.wb.run_manifest(req.run_id)["manifest"]
    assert manifest["stage"] == ("script" if skip else "stress")
    assert manifest["judgmentKind"] == "采用决定"
    if not skip:
        assert sum(len(ex.calls) for ex in env.wb.executors.values()) == 16
    with env.db() as db:
        versions = adopted(db, eid)
        assert ("stress" in versions) != skip
        expected = spcreative.key(versions["script"], versions.get("stress"))
        assert spcreative.get(db, pid, expected) == (CARD if card == CARD else None)
        assert db.execute("SELECT count(*) FROM sp_creative").fetchone()[0] == int(card == CARD)
        assert "creative" not in json.loads(db.execute("SELECT content FROM version WHERE id=?",
                                                       (versions["script"],)).fetchone()[0])


def test_manual_diagnosis_waits_for_adoption(tmp_path, monkeypatch):
    env = Env(tmp_path)
    pid, eid = env.new_episode(config="puggy")
    env.adopt_story(eid)
    script, _ = env.save_adopt(eid, "script", dict(scenes=[dict(id="场01", heading="路边", action="举拍拦车。")]))
    requests = reply_with_card(env, monkeypatch)
    job = env.wb.create_task(eid, "stress", "独立冷读和诊断")
    env.drain(job["runId"])
    req, = requests
    assert req.run_id == job["runId"] and req.purpose == "create"
    report = env.art(eid, "stress")
    vid = report["versions"][-1]["id"]
    with env.db() as db:
        assert not spcreative.get(db, pid, spcreative.key(script, vid))
        assert spcreative.get(db, pid, "run:" + req.run_id) == dict(script=script, card=CARD)
    env.wb.adopt(report["id"], vid, None, "manual-adopt")
    with env.db() as db:
        assert spcreative.get(db, pid, spcreative.key(script, vid)) == CARD


def test_manual_skip_uses_only_the_reviewed_script(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode(config="puggy")
    env.adopt_story(eid)
    wb.set_optional_stage(eid, "stress", True, "只做剧本独审")
    requests = reply_with_card(env, monkeypatch)
    aid = env.art(eid, "script")["id"]
    scenes = [dict(id="场01", heading="路边", action="举拍拦车。")]
    vid = wb.save_manual(aid, None, dict(scenes=scenes), "script-draft")["versionId"]
    job = wb.submit_review(vid, "script-review")
    env.drain(job["runId"])
    assert [req.run_id for req in requests] == [job["runId"]]
    wb.adopt(aid, vid, None, "use-script")
    with env.db() as db:
        assert spcreative.get(db, pid, spcreative.key(vid, None)) == CARD
        assert not spcreative.get(db, pid, spcreative.key(vid, "other-report"))


def test_pre_upgrade_receipt_is_reused_until_material_changes(tmp_path, monkeypatch):
    env = Env(tmp_path)
    _, eid = env.new_episode(config="puggy")
    original = env.wb._continuous_bounded_json
    checked = []
    def replay(*args, **kw):
        if len(args) < 6 or not args[3].endswith(spcreative.RULING):
            return original(*args, **kw)
        cid, kind, vid, instruction, materials, validate = args[:6]
        first = original(cid, kind, vid, instruction[:-len(spcreative.RULING)], materials, validate, **kw)
        count = lambda: sum(len(ex.calls) for ex in env.wb.executors.values())
        before = count()
        again = original(cid, kind, vid, instruction, materials, validate, **kw)
        reused = count()
        changed = original(cid, kind, vid, instruction, dict(materials, newEvidence=True), validate, **kw)
        checked.append((first == again, before == reused, count() == reused + 1, changed[1] != first[1]))
        return changed
    monkeypatch.setattr(env.wb, "_continuous_bounded_json", replay)
    result = env.wb.start_continuous(eid, command_id="resume")
    assert result["state"] == "done", result["reason"]
    assert checked == [(True, True, True, True)]


def test_update_only_on_local_verification(tmp_path, monkeypatch):
    import test_continuous
    env = Env(tmp_path)
    create = env.new_episode
    monkeypatch.setattr(env, "new_episode", lambda: create(config="puggy"))
    monkeypatch.setattr(test_continuous, "Env", lambda path: env)
    requests = reply_with_card(env, monkeypatch)
    test_continuous.test_B_T7_B_T8_stress_repairs(tmp_path, "B-T7", "已解决")
    first, verify = requests
    assert "revise_report" in first.prompt
    assert "上版分类" in verify.prompt and CARD["basis"] in verify.prompt
    meta = env.wb.run_manifest(verify.run_id)["manifest"]
    assert meta["repairStep"]["action"] == "verify"
    assert meta["repairSceneIds"] == ["场01"]
    with env.db() as db:
        versions = adopted(db, meta["episodeId"])
        assert spcreative.get(db, meta["projectId"], spcreative.key(versions["script"], versions["stress"])) == CHANGED
        assert db.execute("SELECT count(*) FROM sp_creative WHERE subject LIKE 'script:%'").fetchone()[0] == 2


def test_archive_frozen_identity_and_reuse(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    monkeypatch.setattr(spexport, "probe_video", lambda p: dict(hasVideo=True, duration=61, width=900, height=1600))
    key, sha, _ = package_fixture(env, pid, b"archive")
    def export():
        return spexport.export(env.wb, "episode", key, sha)["manifest"]
    before = export()
    with env.db() as db:
        spcreative.put(db, pid, "publish:frozen", dict(script="s1", report="r1", card=CARD))
        db.execute("UPDATE delivery SET versions=? WHERE id=?",
                   (dumps(dict(script="s2", stress="r1", publish="frozen")), key))
    assert export() == before
    with env.db() as db:
        db.execute("UPDATE delivery SET versions=? WHERE id=?",
                   (dumps(dict(script="s1", stress="r1", publish="frozen")), key))
    m = export()
    assert m["schema_version"] == "1.0" and "creative" not in m
    assert m["delivery_uid"] != before["delivery_uid"] and m["version_uid"] == before["version_uid"]
    path = spexport.archive_path(env.wb, m["delivery_uid"])
    at = path.stat().st_mtime_ns
    assert export() == m and path.stat().st_mtime_ns == at
    with ZipFile(spexport.archive_path(env.wb, before["delivery_uid"])) as old:
        assert "creative.json" not in old.namelist()
    with ZipFile(path) as z:
        data = json.loads(z.read("creative.json"))
        assert data["creative"] == CARD and data["video_sha256"] == sha
        assert all(data[k] == m[k] for k in ("project_id", "delivery_uid", "version_uid", "work_uid"))
    assert not any(ex.calls for ex in env.wb.executors.values())


def test_director_movie_follows_publish_version(tmp_path, monkeypatch):
    env = Env(tmp_path)
    original = env.script
    def script(eid):
        original(eid)
        with env.db() as db:
            spcreative.record(db, eid, adopted(db, eid)["script"], None, CARD)
    monkeypatch.setattr(env, "script", script)
    case = env.full_episode(config="puggy", deliver=False)
    pid, eid = case["pid"], case["eid"]
    publish = env.art(eid, "publish")["adopted_version_id"]
    client = client_for(env.wb)
    key = upload(client, eid, publish, movie()).json()["selected"]
    with env.db() as db:
        assert spcreative.for_publish(db, pid, publish) == CARD
        spcreative.put(db, pid, "publish:later", dict(script="changed", report=None, card=CHANGED))
    resp = client.post("/api/social/export", data=dict(mode="director", key=eid, selected=key, bindProject=pid))
    assert resp.status_code == 200, resp.text
    uid = resp.json()["manifest"]["delivery_uid"]
    with ZipFile(BytesIO(client.get("/api/social/download/" + uid).content)) as z:
        assert json.loads(z.read("creative.json"))["creative"] == CARD


def test_remake_only_uses_the_rendered_adaptation(tmp_path, monkeypatch):
    env, pid = bound_env(tmp_path)
    store = spexport.RemakeStore(env.wb.store.root, env.wb)
    sid = "rmk_adapt"
    folder = remake_compare.run_dir(store, sid, "s1", 2)
    folder.mkdir(parents=True)
    clip = str(folder.parent / "s1_R02.mp4")
    path = store._dir(sid) / "finecut" / (sid + "_成片.mp4")
    path.parent.mkdir()
    path.write_bytes(b"edited")
    sha = sha256_bytes(b"edited")
    state = dict(id=sid, projectId=pid, projectName="PUGGY ROOM", title="测试", step=5,
                 segments=[dict(id="s1", label="original clip")],
                 prompts={"s1": dict(promptText="summary:\nunselected draft\n\n")},
                 videos={"s1": dict(videoPath=clip, selectedVersion=2)},
                 finecut=dict(outputVideo=str(path), renderedAt=1, renderClips=[clip], renderSha256=sha))
    assert not store._adapted_beats(state, [clip])
    (folder / "input.json").write_text(dumps(dict(prompt=dict(promptText="summary:\nCat builds a cart.\n\nretention_analysis:\nTest."))))
    assert not store._adapted_beats(state, ["original.mp4"])
    state["finecut"]["adaptedBeats"] = store._adapted_beats(state, [clip])
    assert state["finecut"]["adaptedBeats"] == ["Cat builds a cart."]
    store.save(state)
    calls = []
    def model(state, role, executor, req):
        calls.append(req)
        common = dict(title="Cat", description="The cat watches.", tags="cat", topics="Cat", hashtags="#Cat")
        value = {k: {p:common[p] for p in req.schema["properties"][k]["properties"]}
                 for k in ("facebook", "instagram", "tiktok", "youtube")}
        return ExecOutcome(True, structured=dict(value, storyTitle="Cat", creative=CHANGED if len(calls)==1 else CARD))
    monkeypatch.setattr(store, "_resolve_role", lambda *args: (object(), "writer"))
    monkeypatch.setattr(store, "_model_call", model)
    monkeypatch.setattr(spexport, "probe_video", lambda p: dict(hasVideo=True, duration=61, width=900, height=1600))
    result = store.regenerate_publish_copy(sid)
    assert not result.get("publishCopyError"), result.get("publishCopyError")
    assert len(calls) == 1 and "creative" in calls[0].schema["properties"]
    assert "Cat builds a cart." in calls[0].prompt
    assert "unselected draft" not in calls[0].prompt and "original clip" not in calls[0].prompt
    assert "creative" not in result["publishCopy"]
    again = store.regenerate_publish_copy(sid)
    assert len(calls) == 2 and "creative" not in calls[1].schema["properties"]
    assert again["finecut"]["creative"] == CHANGED
    assert spexport.source(env.wb, "remake", sid, "1")["creative"] == CHANGED
    again["finecut"]["creativeRender"] = "another-render"
    store.save(again)
    assert spexport.source(env.wb, "remake", sid, "1")["creative"] is None
