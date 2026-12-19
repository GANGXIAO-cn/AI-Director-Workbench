"""Offline acceptance for the seam between an approved script, a package and filming."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess

import pytest

from helpers import Env
from test_continuous_wake import run_record
from test_videoformats import TEXT, WINDOWS
from workbench import audioremix, bundledfinecut, deliveryrepair, filmauto, filmedit, finecutmedia, productionmusic
from workbench.errors import Conflict
from workbench.storage import canonical, file_sha256
from workbench.videoqueue import VideoQueue


@pytest.mark.parametrize("change", [
    lambda s: s.replace("0–2 s", "0–1.9 s").replace("2–3 s", "1.9–3 s"),
    lambda s: s.replace("on the left", "on the right"),
    lambda s: s.replace("请查收", "请验收"),
    lambda s: s.replace("Image 2", "Image 1"),
])
def test_number_repair_preserves_every_other_piece_of_the_package(change):
    original = TEXT.replace("[Shot 2]", "[Shot 18]")
    reason = "按播放顺序从 [Shot 1] 连续编号"
    assert not deliveryrepair.non_timing_edit_errors(original, TEXT, reason, WINDOWS)
    assert deliveryrepair.non_timing_edit_errors(original, change(TEXT), reason, WINDOWS)


def test_repair_is_bound_to_original_offsets_and_bad_reference_only():
    apply = deliveryrepair.apply_scoped_replacements
    assert apply("one two", [dict(before="one", after="two"), dict(before="two", after="one")]) == "two one"
    for steps in ([dict(before="one", after="new"), dict(before="new", after="late")],
                  [dict(before="one", after="two"), dict(before="ne ", after="xx")]):
        with pytest.raises(ValueError):
            apply("one two", steps)
    with pytest.raises(ValueError):
        apply("aaa", [dict(before="aa", after="bb")])
    original = TEXT.replace("Image 2", "Image 9")
    reason = "正文引用了不存在的参考 Image 9"
    assert not deliveryrepair.non_timing_edit_errors(original, TEXT, reason, WINDOWS)
    assert deliveryrepair.non_timing_edit_errors(original, TEXT.replace("Image 1", "Image 2"), reason, WINDOWS)


def test_one_missing_reference_declaration_does_not_unlock_the_rest_of_the_package():
    from test_videoformats import images
    source = TEXT.replace("Image 2 shows the dry label in shot 2.\n", "")
    problem = "Image 的引用声明与实际素材不一致，每份素材按上传顺序另起一行写明编号及用途"
    def errors(candidate):
        return deliveryrepair.non_timing_edit_errors(source, candidate, problem, WINDOWS, refs=images(2))
    assert not errors(TEXT)
    assert errors(TEXT.replace("coat", "boots"))
    assert errors(TEXT.replace("stops", "runs"))
    assert errors(TEXT.replace("Image 2", "Image 3"))


def test_long_happywan_number_fix_restores_frozen_41_seconds_without_changing_the_32_second_cut():
    from test_videoformats import images
    from workbench import stages
    from workbench.executors.fake import happywan_segment_text
    windows = [dict(id=f"s{i}", order=i, duration_ms=d*1000, segment="G01", continuation="cut", action="The cat waits.")
               for i,d in enumerate([2]*16+[4,5], 1)]
    refs = images(1)
    text = happywan_segment_text(windows, refs)
    damaged = text.replace("[Shot 14]", "[Shot 18]")
    assert damaged != text and "32" in text
    def errors(t):
        return stages.check_segment_prompt("G01", dict(txt=t, refs=refs, prompt_format="happywan"), 41000, "flex",
            windows=windows, profile=dict(format="happywan", maxSeconds=44))
    assert errors(damaged) and not errors(text)
    reason = errors(damaged)[0]["problem"]
    assert not deliveryrepair.non_timing_edit_errors(damaged, text, reason, windows)
    shifted = text.replace("32 s |", "31 s |").replace("] 32", "] 31")
    assert shifted != text and errors(shifted)
    assert deliveryrepair.non_timing_edit_errors(damaged, shifted, reason, windows)


def happy_package(tmp_path, monkeypatch, override):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [2000, 3000], "G02": [7000]}, deliver=False)
    eid = case["eid"]
    correct = TEXT.replace("Image 2 shows the dry label in shot 2.\n", "").replace(
        "2–3 s | She kneels.\n[Shot 2] 3–5", "[Shot 2] 2–5")
    # Model a previously retained package, independent of the newer 09 intake.
    original = deliveryrepair.apply_saved
    def inject(db, eid, versions, spec, plan, prompts):
        prompts["segments"]["G01"].update(txt=override(correct), prompt_format="happywan")
        original(db, eid, versions, spec, plan, prompts)
    monkeypatch.setattr(deliveryrepair, "apply_saved", inject)
    return env, eid, run_record(env, eid, stage="delivery"), correct


def test_package_itself_checks_the_frozen_window_grid(tmp_path, monkeypatch):
    env, eid, _, _ = happy_package(tmp_path, monkeypatch,
        lambda x: x.replace("0–2 s", "0–1 s").replace("2–5 s", "1–5 s"))
    problems, _ = env.wb.delivery_problems(eid, "full")
    assert [(p["segment"], p["stage"]) for p in problems if "分镜窗口" in p["problem"]] == [("G01", "prompts")]
    assert not env.wb.delivery_problems(eid, "trial", ["G02"])[0]


def test_package_number_fix_cannot_smuggle_an_action_or_window_change(tmp_path, monkeypatch):
    env, eid, cid, correct = happy_package(tmp_path, monkeypatch, lambda x: x.replace("Shot 2", "Shot 18"))
    wb = env.wb
    issues, ctx = wb.delivery_problems(eid, "full")
    issue = next(p for p in issues if "连续编号" in p["problem"])
    adopted = deepcopy(ctx["adopted"])
    original = wb._continuous_version(adopted["prompts"])
    sent = []
    def repair(req):
        row = json.loads(req.prompt.splitlines()[-1])
        sent.append((req.purpose, row["segment"], row["current"]["txt"]))
        assert all(s["segment"] == "G01" for s in row["shots"])
        text = correct if len(sent) == 2 else correct.replace("on the left", "on the right")
        return dict(txt=text, durations=[], reason="只补正连号")
    executor = wb.executors[wb.episode_expert(eid)["provider"]]
    executor.script = [repair, repair]
    assert deliveryrepair.repair(wb, cid, issue)
    assert sent == [("delivery_repair", "G01", ctx["prompts"]["segments"]["G01"]["txt"])] * 2
    errors, after = wb.delivery_problems(eid, "full")
    assert not errors
    assert after["prompts"]["segments"]["G01"]["txt"] == correct
    assert after["prompts"]["segments"]["G02"] == ctx["prompts"]["segments"]["G02"]
    assert after["adopted"] == adopted and wb._continuous_version(adopted["prompts"]) == original
    with env.db() as db:
        assert [r[0] for r in db.execute("SELECT segment FROM delivery_segment_patch")] == ["G01"]
        db.execute("CREATE TRIGGER no_extra_write BEFORE INSERT ON delivery_segment_patch "
                   "BEGIN SELECT RAISE(ABORT,'duplicate package write'); END")
    monkeypatch.setattr(wb, "delivery_problems", lambda *_: (issues, ctx))
    assert deliveryrepair.repair(wb, cid, issue)
    assert len(sent) == 2


def test_newer_same_segment_package_correction_wins_over_late_result(tmp_path, monkeypatch):
    env, eid, cid, text = happy_package(tmp_path, monkeypatch, lambda x: x.replace("Shot 2", "Shot 18"))
    wb = env.wb
    errors, ctx = wb.delivery_problems(eid, "full")
    issue = next(p for p in errors if "连续编号" in p["problem"])
    newer = dict(txt=text, durations={}, reason="先收到的有效补正")
    def late(req):
        with env.db() as db:
            db.execute("INSERT INTO delivery_segment_patch VALUES(?,?,?,?)", (
                eid, deliveryrepair.key(ctx["adopted"],ctx["spec"]), "G01", json.dumps(newer)))
        return dict(txt=text, durations=[], reason="迟到的回包")
    wb.executors[wb.episode_expert(eid)["provider"]].script = [late]
    with pytest.raises(Conflict):
        deliveryrepair.repair(wb, cid, issue)
    with env.db() as db:
        assert [json.loads(r[0]) for r in db.execute("SELECT content FROM delivery_segment_patch")] == [newer]


@pytest.mark.parametrize("wrong", ["move_cut", "change_sign", "leave_cut"])
def test_only_retime_the_declared_shot_and_keep_printed_clock_text(tmp_path, monkeypatch, wrong):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [6000], "G02": [4000, 5000]}, deliver=False)
    wb, eid = env.wb, case["eid"]
    with env.db() as db:
        db.execute("UPDATE kickoff SET spec=json_set(spec,'$.segmentMaxSeconds',8) WHERE episode_id=?", (eid,))
    cid = run_record(env, eid, stage="delivery")
    text = ('00:00.000-00:04.000 图片1 举起牌子“00:01-00:02”。\n'
            '00:04.000-00:09.000 图片1 收起牌子。')
    apply = deliveryrepair.apply_saved
    def retained(db, eid, versions, spec, plan, prompts):
        prompts["segments"]["G02"]["txt"] = text
        apply(db, eid, versions, spec, plan, prompts)
    monkeypatch.setattr(deliveryrepair, "apply_saved", retained)
    errors, ctx = wb.delivery_problems(eid, "full")
    problem = next(p for p in errors if p.get("kind") == "segment_duration")
    adopted = deepcopy(ctx["adopted"])
    target = 0 if wrong == "leave_cut" else 1
    correct = text.replace("00:09.000", "00:08.000")
    bad = correct
    if wrong == "change_sign":
        bad = correct.replace("00:01-00:02", "00:01-00:03")
    elif wrong == "move_cut":
        bad = correct.replace("00:04.000", "00:03.000")
    else:
        correct = correct.replace("00:04.000", "00:03.000")
    sent = []
    def reply(req):
        material = json.loads(req.prompt.splitlines()[-1])
        shot = material["shots"][target]
        sent.append((req.purpose, material["segment"], material["current"]["txt"]))
        return dict(txt=bad if len(sent) == 1 else correct, reason="只缩短一个停顿",
                    durations=[dict(shot=shot["id"], ms=shot["duration_ms"]-1000)])
    wb.executors[wb.episode_expert(eid)["provider"]].script = [reply, reply]
    assert deliveryrepair.repair(wb, cid, problem)
    assert sent == [("delivery_repair", "G02", text)] * 2
    errors, revised = wb.delivery_problems(eid, "full")
    assert not errors and revised["adopted"] == adopted
    assert revised["prompts"]["segments"]["G02"]["txt"] == correct
    assert revised["prompts"]["segments"]["G01"] == ctx["prompts"]["segments"]["G01"]
    assert [s["duration_ms"] for s in revised["plan"]["shots"]] == (
        [6000, 3000, 5000] if target == 0 else [6000, 4000, 4000])


def test_official_printed_cut_follows_the_start_of_its_shot_not_each_continuation():
    from test_h3rework import ORIGINAL
    shots = [dict(id="a", order=1, duration_ms=2000), dict(id="b", order=2, duration_ms=2000, continuation="same"),
             dict(id="c", order=3, duration_ms=5000)]
    shifted = ORIGINAL.replace("At 00:04.000", "At 00:03.000")
    assert shifted != ORIGINAL
    deliveryrepair._check_retiming(ORIGINAL, shifted, shots, {"a": 1000})
    deliveryrepair._check_retiming(ORIGINAL, ORIGINAL, shots, {"c": 4000})
    for draft, change in [(shifted, {"c": 4000}), (ORIGINAL, {"a": 1000}),
                          (shifted.replace("sits", "stands"), {"a": 1000})]:
        with pytest.raises(ValueError):
            deliveryrepair._check_retiming(ORIGINAL, draft, shots, change)


def test_restoring_a_missing_second_does_not_release_another_printed_cut():
    shots = [dict(id=str(i), duration_ms=3000) for i in range(3)]
    text = "00:00-00:02 Open.\n00:03-00:06 Enter.\n00:06-00:09 Sit."
    fixed = text.replace("00:02", "00:03")
    issue = "时间句缺少 2–3 秒"
    assert not deliveryrepair.non_timing_edit_errors(text, fixed, issue, shots)
    assert deliveryrepair.non_timing_edit_errors(text, fixed.replace("00:06", "00:05"), issue, shots)


@pytest.mark.parametrize("state", ["历史交付", "已结束", "开工受阻", "等待自动重试", "待开工", "已开工", "不生成视频"])
def test_delivery_records_the_actual_start_result_without_extra_dispatch(tmp_path, monkeypatch, state):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000]}, deliver=False)
    wb, eid = env.wb, case["eid"]
    cid = run_record(env, eid, stage="delivery")
    requests = []
    def resume(service, did):
        requests.append(did)
        return dict(state=state, error="测试阻塞" if state == "开工受阻" else "")
    monkeypatch.setattr(filmauto, "resume_delivery", resume)
    before = len(env.codex.calls)
    assert wb._continuous_delivery(cid)
    record = wb._continuous_record(cid)
    did = record["cursor"]["deliveryId"]
    assert wb.verify_delivery(did)["ok"] and record["state"] == "done"
    assert state in record["reason"]
    if state == "开工受阻":
        assert "测试阻塞" in record["reason"]
    assert requests == [did] and len(env.codex.calls) == before
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM delivery").fetchone()[0] == 1


@pytest.mark.parametrize("state", ["enabled", "backup"])
def test_score_choice_survives_a_real_package_and_does_not_follow_native_audio(tmp_path, state):
    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000]}, deliver=False)
    wb, eid = env.wb, case["eid"]
    prior = env.art(eid, "publish")["versions"][-1]["content"]
    env.save_adopt(eid, "publish", dict(prior, music=state), "score-selection")
    root = Path(wb.deliver(eid, "full", "score")["path"])
    item = json.loads((root/"episode.json").read_bytes())
    assert item["workbench"]["finecut"]["music"] == ("备用" if state == "backup" else "启用")
    spec = productionmusic.brief(item)
    assert spec["musicState"] == state
    assert spec["style"] and spec["publish"] == env.art(eid, "publish")["adopted_version_id"]


def two_tones(data):
    source, bgm = data/"sample"/"result.mp4", data/"score.wav"
    source.parent.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=108x192:r=30:d=2.5",
                    "-f", "lavfi", "-i", "sine=frequency=500:duration=2.5", "-c:v", "libx264", "-c:a", "aac",
                    "-shortest", str(source)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=1000:duration=2",
                    str(bgm)], check=True)
    return source, bgm


def tone_level(path, hz, at=.25):
    import numpy as np
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-ss", str(at), "-t", "0.5",
                                   "-vn", "-ac", "1", "-ar", "48000", "-f", "f32le", "-"])
    samples = np.frombuffer(raw, dtype=np.float32)
    return abs(np.fft.rfft(samples)[hz // 2]) / len(samples)


def test_regular_render_and_explicit_remix_keep_prior_audio_windows(tmp_path):
    queue = VideoQueue(tmp_path)
    video, bgm = two_tones(tmp_path)
    folder = queue.root/"film"/"finecut"
    work = folder/"精剪过程"
    work.mkdir(parents=True)
    inputs = dict(clips=[dict(segment="G01", video=str(video.relative_to(tmp_path)),
                              review=dict(usableStart=0, usableEnd=2))],
                  bgm=bgm.name, bgmSha256=file_sha256(bgm), musicState="backup")
    movie = folder/"final.mp4"
    enabled = folder/"with-music.mp4"
    filmedit.render(tmp_path, dict(inputs, musicState="enabled"), [], enabled)
    filmedit.render(tmp_path, inputs, [], movie, copy_picture=enabled)
    assert tone_level(movie, 500) > .01 and tone_level(enabled, 1000) > .002
    assert tone_level(movie, 1000) < tone_level(enabled, 1000) / 30
    (work/"cut_raw.mov").symlink_to(video)
    (folder/"inputs.json").write_bytes(canonical(inputs))
    (folder/"render.json").write_bytes(canonical(dict(state="已出片", published="current", revision="current")))
    (work/"expert-plan.json").write_bytes(canonical(dict(plan={"cuts": []})))
    (work/"edit.json").write_bytes(canonical(dict(clips=[dict(segment="G01", source_db=0)])))
    (work/"segments.json").write_bytes(canonical(dict(segments=[dict(rough_t0=0)])))
    timeline = dict(total=2, clips=[dict(src0=0, src1=2, out0=0, out1=2)], music=[], events=[],
                    sourceWindowOverrides={"G01":[dict(source="original-2", startMs=1000, endMs=2000, db=-6)]})
    (work/"timeline.json").write_bytes(canonical(timeline))
    result = audioremix.remix_existing_music(queue, "film")
    assert result["audioRemix"]["videoPacketsUnchanged"] and tone_level(movie, 1000) > .002
    assert tone_level(movie, 500, 1.25) / tone_level(movie, 500) == pytest.approx(.5, abs=.04)
    digest = file_sha256(movie)
    assert audioremix.remix_existing_music(queue, "film") == result
    assert file_sha256(movie) == digest


def test_old_backup_handoff_survives_restart_and_only_director_adds_music(tmp_path, monkeypatch):
    env = Env(tmp_path/"episode")
    case = env.full_episode(segments={"G01": [5000]}, deliver=False)
    wb, eid = env.wb, case["eid"]
    prior = env.art(eid, "publish")["versions"][-1]["content"]
    env.save_adopt(eid, "publish", dict(prior, music="backup"), "backup")
    item = wb.deliver(eid, "full", "package")
    did, data = item["deliveryId"], wb.store.root
    brief = productionmusic.brief(json.loads((Path(item["path"])/"episode.json").read_bytes()))
    queue = VideoQueue(data)
    folder = queue.root/did/"finecut"
    work = folder/finecutmedia.WORK
    video, bgm = two_tones(data)
    review = video.parent/"expert"/"visual-review.json"
    review.parent.mkdir()
    review.write_bytes(canonical(dict(evidence=dict(sha256=file_sha256(video)),
                                      visualReview=dict(usableStart=0, usableEnd=2.5))))
    with queue.db() as db:
        db.execute("INSERT INTO job(delivery,segment,state,adopted,deps) VALUES(?,'G01','已采用','sample','[]')", (did,))
        db.execute("INSERT INTO soundtrack(delivery,brief,state,audio) VALUES(?,?,'已就绪',?)",
                   (did, json.dumps(brief), bgm.name))
        productionmusic.prepare_handoff(queue, db, db.execute("SELECT * FROM soundtrack").fetchone())
    inputs = json.loads((folder/"inputs.json").read_bytes())
    assert inputs["musicState"] == "backup" and inputs["bgmAudioReady"] and not inputs["bgmListened"]
    # Pre-upgrade handoffs have no flag. Recover from this package, even after a newer publication.
    inputs.pop("musicState")
    (folder/"inputs.json").write_bytes(canonical(inputs))
    env.save_adopt(eid, "publish", dict(prior, music="enabled"), "new-copy")
    from workbench import videoplan
    with pytest.raises(ValueError, match="有效图文交付"):
        videoplan.material(data, did)
    with env.db() as db:
        db.execute("UPDATE project SET config_id='marketing_tiktok' WHERE id=?", (case["pid"],))
        db.execute("UPDATE kickoff SET spec=json_set(spec,'$.targetDuration','story_driven') WHERE episode_id=?", (eid,))
    seen = []
    def plan(data, delivery, work, inputs, *args, **kwargs):
        seen.append(inputs.get("musicState"))
        value = dict(cuts=[dict(segment="G01",start=0,end=2,speed=1,note="留原声")], dialogueDurations={},
                     events=[],musicBreaks=[],summary="检验配乐",baseGain=-7,exactTiming=["G01"])
        (work/"expert-plan.json").write_bytes(canonical(dict(plan=value)))
        return value
    monkeypatch.setattr(bundledfinecut, "editing_plan", plan)
    monkeypatch.setattr(bundledfinecut, "episode_expert", lambda *a: (None,None,None,folder))
    monkeypatch.setattr("workbench.videoreview.verify_movie", lambda *a, **kw: dict(decision="adopt"))
    filmedit.advance(wb, VideoQueue(data))
    assert filmedit.status(folder)["state"] == "已出片", filmedit.status(folder)
    assert seen == ["backup"]
    assert finecutmedia.recipe(work)["timeline"]["music"] == []
    movie = folder/"final.mp4"
    assert tone_level(movie, 500) > .01 and tone_level(movie, 1000) < .0005
    digest = file_sha256(movie)
    filmedit.advance(wb, VideoQueue(data))
    assert file_sha256(movie) == digest and seen == ["backup"]
    assert json.loads((folder/"inputs.json").read_bytes()) == inputs
    result = audioremix.remix_existing_music(queue, did)
    assert result["audioRemix"]["videoPacketsUnchanged"]
    assert finecutmedia.recipe(work)["timeline"]["music"] and tone_level(movie, 1000) > .002
