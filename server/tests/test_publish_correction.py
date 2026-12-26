"""Stage 10. Exercise real intake, retry and packaging with isolated, synthetic replies."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from helpers import Env
from workbench import manuscriptscope, publishing, publishreview, savedreply
from workbench.db import transaction
from workbench.executors.base import ExecOutcome
from workbench.executors.fake import draft, sections
from workbench.storage import canonical, sha256_bytes


def setup_copy(tmp_path, count=2, *, wide=False):
    env = Env(tmp_path)
    wb = env.wb
    segments = {f"G{i:02}": [4000] for i in range(1, count + 1)}
    case = env.full_episode(segments=segments, through_plan=True,
                            spec_overrides={"aspectRatio": "16:9"} if wide else None)
    eid = case["eid"]
    vid, _ = env.save_adopt(eid, "prompts", env.prompts_for(case["plan"], case["img"]["versionId"]))
    env.review_segments(vid, segments)
    wb.set_publish_settings(case["pid"], dict(copy_format="instrumental_v1", hook_emoji="🐱", title_prefix="Old "))
    with env.db() as db:
        windows = wb._publish_basis(db, eid)["segments"]
    desc = "Night at the gate." + ("\n00:00 The gate\n00:04 The bell" if wide else "")
    content = dict(
        platforms=dict(
            youtube=dict(title="Original title", description=desc+"\n\n#Afu #Gate #Night", tags="watchdog, night shift"),
            facebook=dict(title="The night watch", description="The door is open.", topics="Gate Night Afu"),
            instagram=dict(description="Quiet paws.", topics="Afu Quiet Gate"),
            tiktok=dict(title="A noise!", description="Hear the bell?", hashtags="#Gate #Afu #Bell", tags="night, bell"),
        ),
        music="enabled", tempoBpm=116, suno_style="Light strings", suno_exclude="vocals, choir",
        cues=[dict(segment=s["segment"], at=s["at"], action=f"拍点 {i}") for i, s in enumerate(windows, 1)],
    )
    return env, eid, env.role_executor(eid, "create", "publish"), content


def send(obj):
    return lambda req: ExecOutcome(True, text=json.dumps(obj, ensure_ascii=False))


def saved(env, rid):
    with env.db() as db:
        run = db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone()
        assert run["status"] == "succeeded", run["diagnostic"]
        version, = db.execute("SELECT * FROM version WHERE source_run_id=?", (rid,)).fetchall()
    return version["id"], json.loads(version["content"])


def upstream(env, eid):
    with env.db() as db:
        return [tuple(row) for row in db.execute(
            "SELECT a.stage,a.adopted_version_id,count(v.id) FROM artifact a LEFT JOIN version v ON v.artifact_id=a.id "
            "WHERE a.episode_id=? AND a.stage!='publish' GROUP BY a.id ORDER BY a.stage", (eid,))]


def test_missing_six_repaired_in_one_run_and_delivered(tmp_path):
    env, eid, writer, full = setup_copy(tmp_path, 25, wide=True)
    wb = env.wb
    missing = {5, 8, 9, 12, 13, 17}
    first = deepcopy(full)
    first["cues"] = [r for i, r in enumerate(full["cues"], 1) if i not in missing]
    second = deepcopy(full)
    second["platforms"]["youtube"]["title"] = "Unrequested rewrite"
    second["cues"][0]["action"] = "Unrequested change"
    before = upstream(env, eid)
    writer.script = [send(first), send(second)]
    rid = wb.create_task(eid, "publish", "写发布稿")["runId"]
    env.drain(rid)
    vid, content = saved(env, rid)
    assert content["cues"] == full["cues"] and content["title"] == "Original title"
    requests = [r for r in writer.calls if r.run_id == rid]
    assert [r.attempt for r in requests] == [1, 2]
    assert set(requests[1].schema["required"]) == {"cues"}
    assert "全部" in requests[0].prompt and "按发布依据选段" not in requests[0].prompt
    assert all(f"G{i:02}" in requests[1].prompt for i in missing)
    art = env.art(eid, "publish")
    assert len(art["versions"]) == 1 and not art["adopted_version_id"]
    wb.adopt(art["id"], vid, None, "adopt")
    result = wb.deliver(eid, "full", "package")
    assert wb.verify_delivery(result["deliveryId"])["ok"]
    episode = json.loads((Path(result["path"])/"episode.json").read_bytes())
    assert episode["workbench"]["finecut"]["cues"] == full["cues"]
    assert upstream(env, eid) == before


def test_mixed_missing_fields_accept_only_repaired_rows_and_keep_multiple_cues(tmp_path):
    env, eid, writer, full = setup_copy(tmp_path)
    first = deepcopy(full)
    del first["platforms"]["tiktok"]["tags"]
    first["suno_exclude"] = "choir"
    first["cues"][0]["at"] = "00:01"
    first["cues"].insert(1, dict(segment="G01", at="00:03", action="停拍"))
    first["cues"][2]["at"] = "00:30"
    second = dict(platforms=dict(tiktok=dict(tags="bell")), suno_exclude="vocals",
                  cues=[dict(segment="G02", action="拉弦")])
    writer.script = [send(first), send(second)]
    rid = env.wb.create_task(eid, "publish", "补齐缺项")["runId"]
    env.drain(rid)
    _, content = saved(env, rid)
    assert content["cues"] == first["cues"][:2] + [dict(full["cues"][1], action="拉弦")]
    assert content["platforms"]["tiktok"]["tags"] == "bell" and content["suno_exclude"] == "vocals"
    assert set(env.request(rid).schema["required"]) == {"platforms", "cues", "suno_exclude"}


@pytest.mark.parametrize("mode", ["full", "delta", "wrong_row", "switch"])
def test_two_cues_in_one_segment_keep_their_own_time_and_order(tmp_path, mode):
    env, eid, writer, full = setup_copy(tmp_path)
    wb = env.wb
    early = dict(segment="G01", at="00:01", action="鸣铃")
    later = dict(segment="G01", at="00:03", action="收尾")
    first = dict(full, cues=[dict(early, action=""), later, full["cues"][1]])
    wrong = dict(later, action="误改后一道", at="3s")
    corrections = {"full": [dict(early, at="1s"), wrong, full["cues"][1]],
                   "delta": [dict(segment="G01", action=early["action"])],
                   "wrong_row": [wrong], "switch": [wrong]}
    writer.script = [send(first), send(dict(cues=corrections[mode]))]
    rid = wb.create_task(eid, "publish", "补第一段第一处音乐动作")["runId"]
    env.drain(rid)
    assert [r.attempt for r in writer.calls if r.run_id == rid] == [1, 2]
    if mode in ("wrong_row", "switch"):
        assert not env.art(eid, "publish")["versions"]
        if mode == "wrong_row":
            return
        other, provider = (env.ag, "antigravity") if writer is env.codex else (env.codex, "codex")
        wb.save_stage_executor(env.art(eid, "publish")["id"], "create", provider, command_id="change")
        other.script = [send(dict(cues=[early]))]
        rid = wb.retry_run(rid, command_id="finish-missing")["runId"]
        env.drain(rid)
        assert len([r for r in other.calls if r.run_id == rid]) == 1
    assert saved(env, rid)[1]["cues"] == [early, later, full["cues"][1]]


@pytest.mark.parametrize("problem", ["unknown", "blank", "wrong_time", "missing_action"])
def test_only_faulty_cue_is_repaired(tmp_path, problem):
    env, eid, writer, full = setup_copy(tmp_path)
    first = deepcopy(full)
    bad = first["cues"][1]
    if problem == "missing_action":
        bad.pop("action")
    else:
        bad.update(dict(unknown=dict(segment="G99"), blank=dict(action=" "), wrong_time=dict(at="00:01"))[problem])
    writer.script = [send(first), send({"cues": [full["cues"][1]]})]
    rid = env.wb.create_task(eid, "publish", "补齐对位")["runId"]
    env.drain(rid)
    assert saved(env, rid)[1]["cues"] == full["cues"]
    assert env.request(rid).schema["required"] == ["cues"]


def interrupted(env, eid, first, second, reason):
    wb = env.wb
    rid = wb.create_task(eid, "publish", "留存回复")["runId"]
    folder = wb.store.run_dir(rid)
    (folder/"work").mkdir(exist_ok=True)
    for n, value in enumerate((first, second), 1):
        if value is None:
            continue
        data = canonical(value) if isinstance(value, dict) else value.encode()
        (folder/f"raw-response-{n}.txt").write_bytes(data)
        (folder/"work"/f"intake-{n}.json").write_bytes(canonical(dict(
            runId=rid, purpose="create", replyFormat="fields-v2", digest=sha256_bytes(data), model="mock")))
    with transaction(wb.db_path) as db:
        wb._finish(rid, "failed", reason=reason, diagnostic="旧收稿错误", attempts=int(second is not None), db=db)
    return rid


@pytest.mark.parametrize("reason", ["回包两次不符合契约", "服务重启时中断"])
@pytest.mark.parametrize("partial", [True, False])
def test_recovery_preserves_first_reply_and_reuses_second_without_call(tmp_path, reason, partial):
    env, eid, writer, full = setup_copy(tmp_path)
    first = deepcopy(full)
    first["cues"].pop()
    second = deepcopy(full)
    second["platforms"]["youtube"]["title"] = "Wrong"
    second["cues"][0]["action"] = "Wrong"
    if partial:
        second = {"cues": [full["cues"][1]]}
    rid = interrupted(env, eid, first, second, reason)
    folder = env.wb.store.run_dir(rid)
    originals = [p.read_bytes() for p in sorted(folder.glob("raw-response-*.txt"))]
    calls = len(writer.calls)
    result = env.wb.retry_run(rid, command_id="resume")
    assert result["runId"] == rid
    env.drain(rid)
    assert env.wb.retry_run(rid, command_id="resume") == result
    _, content = saved(env, rid)
    assert content["title"] == "Original title" and content["cues"] == full["cues"]
    assert [p.read_bytes() for p in sorted(folder.glob("raw-response-*.txt"))] == originals
    assert len(writer.calls) == calls
    with env.db() as db:
        assert db.execute("SELECT format_attempts FROM run WHERE id=?", (rid,)).fetchone()[0] == 1


def test_recovery_never_silently_chooses_duplicate_keys(tmp_path):
    env, eid, _, full = setup_copy(tmp_path)
    first = dict(full, cues=full["cues"][:1])
    rid = interrupted(env, eid, first, '{"music":"backup",'+json.dumps(full)[1:], "回包两次不符合契约")
    with env.db() as db:
        run = db.execute("SELECT * FROM run WHERE id=?", (rid,)).fetchone()
        task = db.execute("SELECT * FROM task WHERE id=?", (run["task_id"],)).fetchone()
        manifest, _ = env.wb.store.load_manifest(run["manifest_relpath"])
        assert savedreply.candidate(env.wb, db, run, task, manifest, run["reason"]) is None


def test_wrong_cue_row_and_platform_are_not_authorized_by_another_quote():
    doc = dict(cues=[dict(action="铃响"), dict(action="停拍")],
               platforms=dict(youtube=dict(title="Blue"), tiktok=dict(title="Red")))
    for fix in [dict(field="cues", quote="铃响", row=2),
                dict(field="platforms", quote="Blue", platform="tiktok", key="title")]:
        assert publishreview.validate_fixes(dict(action="revise", fixes=[dict(fix, instruction="只改这一项")]), doc)


def test_platform_and_nested_music_fix_reach_the_package_with_frozen_settings(tmp_path):
    env, eid, writer, full = setup_copy(tmp_path)
    wb = env.wb
    writer.script = [send(dict(full, suno_style="4/4 instrumental comedic score at 116 BPM; strings"))]
    rid = wb.create_task(eid, "publish", "发布文案")["runId"]
    env.drain(rid)
    base, old = saved(env, rid)
    assert old["suno_style"] == "116 BPM, 4/4 instrumental comedic score; strings"
    with env.db() as db:
        pid = db.execute("SELECT project_id FROM episode WHERE id=?", (eid,)).fetchone()[0]
    wb.set_publish_settings(pid, dict(copy_format="instrumental_v1", hook_emoji="🐱", title_prefix="New "))
    scope = dict(platforms=["tiktok.title", "youtube.description"], suno_style=None)
    fix = wb.create_task(eid, "publish", "只改点名栏目", base_version_id=base, manuscript_scope=scope)["runId"]
    wb.set_publish_settings(pid, dict(copy_format="instrumental_v1", hook_emoji="🦴", title_prefix="Latest "))
    style = "116 BPM, warm strings"
    patches = dict(youtube=dict(description="New lead.\n#Dog #Gate #Rain"), tiktok=dict(title="Who is there?"),
                   facebook=dict(description="Unrequested rewrite"))
    writer.script = [lambda r: draft(r, platforms=patches, extraFields=dict(suno_style=style))]
    env.drain(fix)
    vid, result = saved(env, fix)
    expected = deepcopy(old)
    expected["suno_style"] = style
    for site in ("youtube", "tiktok"):
        expected["platforms"][site].update(patches[site])
    assert result == expected
    local = json.loads(sections(env.request(fix).prompt)["local_material"])
    assert set(local["platforms"]) == {"youtube", "tiktok"}
    assert set(local["platforms"]["youtube"]) == {"description"}
    with env.db() as db:
        for table, column in [("version_publish_config", "settings"), ("version_publish_basis", "basis")]:
            a, b = db.execute(f"SELECT {column} FROM {table} WHERE version_id IN (?,?)", (base, vid)).fetchall()
            assert json.loads(a[0]) == json.loads(b[0])
    wb.adopt(env.art(eid, "publish")["id"], vid, None, "adopt-fix")
    delivery = wb.deliver(eid, "full", "package-fix")
    assert wb.verify_delivery(delivery["deliveryId"])["ok"]
    path = Path(delivery["path"])
    assert style in (path/"01_发布包.md").read_text()
    assert style in (path/"episode.json").read_text()


def test_wrong_chapter_repaired_without_replacing_other_platforms(tmp_path):
    env, eid, writer, full = setup_copy(tmp_path, wide=True)
    first = deepcopy(full)
    first["platforms"]["youtube"]["description"] = "00:00 First\n99:59 Last\n#Cat #Dog #Pet"
    desc = full["platforms"]["youtube"]["description"]
    writer.script = [send(first), send(dict(platforms=dict(youtube=dict(description=desc, title="Wrong"))))]
    rid = env.wb.create_task(eid, "publish", "发布稿")["runId"]
    env.drain(rid)
    result = saved(env, rid)[1]
    assert result["platforms"]["youtube"]["description"] == desc
    assert result["title"] == "Original title"
    assert env.request(rid).schema["properties"]["platforms"]["properties"]["youtube"]["required"] == ["description"]


def test_switch_after_incomplete_correction_keeps_both_replies_and_allows_one_request(tmp_path, legacy_text_snapshot):
    env, eid, writer, full = setup_copy(tmp_path, 3)
    wb = env.wb
    first = dict(full, cues=full["cues"][:1])
    second = dict(cues=full["cues"][1:2], platforms=dict(youtube=dict(title="Wrong")))
    writer.script = [send(first), send(second)]
    rid = wb.create_task(eid, "publish", "音乐对位")["runId"]
    env.drain(rid)
    assert not env.art(eid, "publish")["versions"]
    assert [r.attempt for r in writer.calls if r.run_id == rid] == [1, 2]
    other, provider = (env.ag, "antigravity") if writer is env.codex else (env.codex, "codex")
    wb.save_stage_executor(env.art(eid, "publish")["id"], "create", provider, command_id="switch-writer")
    other.script = [send(dict(cues=full["cues"][2:]))]
    key = "director:format-switch:1"
    child = wb.retry_run(rid, command_id=key)["runId"]
    assert child != rid
    env.drain(child)
    assert wb.retry_run(rid, command_id=key)["runId"] == child
    request, = [r for r in other.calls if r.run_id == child]
    assert not [r for r in writer.calls if r.run_id == child]
    assert request.schema["required"] == ["cues"]
    assert "cues.G03" in request.prompt and "cues.G01" not in request.prompt
    _, result = saved(env, child)
    assert result["title"] == "Original title" and result["cues"] == full["cues"]


def test_duplicate_first_field_is_open_for_repair_without_erasing_other_columns(tmp_path):
    env, eid, writer, full = setup_copy(tmp_path)
    raw = json.dumps(full).replace('"title": "Original title"', '"title": "One", "title": "Two"')
    writer.script = [lambda r: ExecOutcome(True, text=raw), send(dict(platforms=dict(youtube=dict(title="Three"))))]
    rid = env.wb.create_task(eid, "publish", "发布稿")["runId"]
    env.drain(rid)
    _, result = saved(env, rid)
    assert result["title"] == "Three" and result["cues"] == full["cues"]
    assert env.request(rid).schema["required"] == ["platforms"]


def test_location_respects_quoted_columns_and_does_not_mask_delivery_aliases():
    doc = dict(title="Blue", tags=["one"], body="First", extraFields=dict(credit="M", label="Keep"),
               platforms=dict(youtube=dict(title="Blue", tags="one"), facebook=dict(description="First", hashtags="Old"),
                              tiktok=dict(title="Blue")), cues=[dict(segment="G01", at="00:01", action="响铃")])
    fix = dict(field="platforms", quote="Blue", instruction="换个标题")
    assert publishreview.validate_fixes(dict(action="revise", fixes=[fix]), doc)
    scope = publishreview.repair_scope([dict(fix, platform="youtube", key="title"),
        dict(fix, platform="facebook", key="topics", quote="Old"),
        dict(fix, field="extraFields", key="credit", quote="M")], doc)
    new = manuscriptscope.merge("publish", doc, scope, dict(
        platforms=dict(youtube=dict(title="Green"), facebook=dict(topics="New"), tiktok=dict(title="Wrong")),
        extraFields=dict(credit="S", label="Wrong")))
    assert new["title"] == new["platforms"]["youtube"]["title"] == "Green"
    assert new["platforms"]["tiktok"] == doc["platforms"]["tiktok"]
    assert new["platforms"]["facebook"] == dict(description="First", hashtags="New")
    assert new["extraFields"] == dict(credit="S", label="Keep")
    changed = manuscriptscope.merge("publish", doc, dict(body=None), dict(body="New body"))
    assert changed["platforms"]["facebook"]["description"] == "New body"
    cue = manuscriptscope.merge("publish", doc, dict(cues=["1"]), dict(cues=[dict(action="收音")]))
    assert cue["cues"] == [dict(doc["cues"][0], action="收音")]
    with pytest.raises(ValueError, match="拍摄段"):
        manuscriptscope.merge("publish", doc, dict(cues=["1"]), dict(cues=[dict(segment="G02", action="越界")]))


def test_16_9_chapters_stay_before_topics_and_are_never_silently_truncated():
    from workbench.errors import Rejected
    chapters = [dict(at="00:00", label="The gate"), dict(at="00:04", label="The bell")]
    slots = [dict(at="00:00.000–00:08.000")]
    result = publishing.youtube_description("Intro\n#Bell #Door #Night", "16:9", chapters, slots)
    assert result.endswith("00:04 The bell\n\n#Bell #Door #Night")
    for desc in ("00:02 Starts late", "00:00 One\n00:00 Two", "00:00 One\n00:08 End", "中"*1666):
        with pytest.raises(Rejected):
            publishing.youtube_description(desc, "16:9", chapters, slots)
    assert publishing.youtube_description("Intro", "9:16", chapters, slots) == "Intro"
