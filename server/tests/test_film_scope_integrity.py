"""Offline acceptance of the decision, rework and editing boundaries of stages 12–13."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from test_direct_review_inputs import rework
from test_h3rework import ORIGINAL, OLD, NEW, EDIT, prior_submission, frozen_board
from test_video_audio_evidence import review_fixture
import test_video_binding_recovery as bindings
import test_video_continuity as continuity
from workbench import h3rework, videosegment, videoplan, videoreview, videojoin, filmedit
from workbench.executors.base import ExecOutcome
from workbench.storage import canonical, file_sha256


# Register the existing offline fixtures under local, descriptive names.
join_case = bindings.case
planning = continuity.planning


def replies(monkeypatch, sequence):
    calls = []

    def start(req):
        calls.append(req)
        return ExecOutcome(True, structured=sequence.pop(0))

    executor = SimpleNamespace(start=start)
    for module in (videoplan, videosegment):
        monkeypatch.setattr(module, "episode_expert", lambda *_: (executor, {}, {}, None))
    return calls


@pytest.mark.parametrize("reverse", [True, False])
def test_conflicting_decisions_are_never_resolved_by_reply_order(tmp_path, monkeypatch, planning, reverse):
    conflict = [continuity.independent("B"), continuity.dependent()]
    if reverse:
        conflict.reverse()
    old = [continuity.independent(s) for s in "ACD"]
    replacement = continuity.independent("B") if reverse else continuity.dependent()
    calls = replies(monkeypatch, [dict(decisions=old+conflict),
                                  dict(decisions=[replacement, dict(old[0], reason="不得覆盖")])])
    result = videoplan.plan(tmp_path, "d", tmp_path)
    saved = json.loads((tmp_path/"continuity-plan.json").read_bytes())
    assert len(calls) == 2 and "只补齐其余段" in calls[1].prompt
    assert saved["decisions"] == [old[0], replacement, *old[1:]]
    assert bool(result) == (not reverse)
    assert videoplan.plan(tmp_path, "d", tmp_path) == result and len(calls) == 2


def test_unsettled_conflict_after_correction_never_authorizes_start(tmp_path, monkeypatch, planning):
    pair = [continuity.dependent(), continuity.independent("B")]
    kept = [continuity.independent(s) for s in "ACD"]
    calls = replies(monkeypatch, [dict(decisions=kept+pair), dict(decisions=pair),
                                 dict(decisions=[continuity.dependent()])])
    with pytest.raises(videoplan.RetryablePlanError):
        videoplan.plan(tmp_path, "d", tmp_path)
    assert not (tmp_path/"continuity-plan.json").exists()
    assert json.loads((tmp_path/"continuity-plan-partial.json").read_bytes())["decisions"] == kept
    assert len(calls) == 2
    assert videoplan.plan(tmp_path, "d", tmp_path)[0]["target"] == "B"
    assert len(calls) == 3 and "只补齐其余段" in calls[-1].prompt


def test_foreign_decision_does_not_disappear_on_partial_resume(tmp_path, monkeypatch, planning):
    kept = [continuity.independent(s) for s in "ABCD"]
    extra = [continuity.independent("unknown")]
    calls = replies(monkeypatch, [dict(decisions=kept+extra), dict(decisions=extra), dict(decisions=[])])
    with pytest.raises(videoplan.RetryablePlanError):
        videoplan.plan(tmp_path, "d", tmp_path)
    assert len(calls) == 2 and not (tmp_path/"continuity-plan.json").exists()
    assert videoplan.plan(tmp_path, "d", tmp_path) == [] and len(calls) == 3
    assert json.loads((tmp_path/"continuity-plan.json").read_bytes())["decisions"] == kept


BOARD = [dict(id="door", order=1, segment="A"), dict(id="cat", order=2, segment="A"),
         dict(id="scooter", order=3, continuation="same", segment="A")]
CAT = "the cat sits up."
OTHER = dict(shot=2, before=CAT, after="the cat jumps.")


def retake(tmp_path, monkeypatch, windows, diagnosis):
    frozen_board(tmp_path, monkeypatch, BOARD)
    previous = tmp_path / "round-0"
    prior_submission(previous, ORIGINAL)
    (previous/"expert").mkdir()
    change = " ".join(f"[Shot {i}]" for i in windows) + " 修正动作落点"
    decision = dict(affectedShots=windows, localChange=change, diagnosis=diagnosis)
    (previous/"expert/visual-review.json").write_bytes(canonical(dict(visualReview=decision)))
    return tmp_path, "d", "A", tmp_path / "round-1", change, []


def test_h3_one_playback_shot_does_not_authorize_its_other_action(tmp_path, monkeypatch):
    args = retake(tmp_path, monkeypatch, [3], dict(promptQuote=OLD))
    calls = replies(monkeypatch, [dict(edits=[OTHER]), dict(edits=[EDIT]), dict(action="确认提交", reason="落实")])
    for _ in range(2):
        assert h3rework.confirmed_rework(*args) == ORIGINAL.replace(OLD, NEW)
    assert [r.purpose for r in calls] == ["revise", "revise", "prompt_confirmation"]
    assert '"allowedWindows":[3]' in calls[0].prompt


@pytest.mark.parametrize("windows", [[2, 3], [3]])
def test_legacy_scope_needs_a_locator_only_when_a_shot_is_partly_protected(tmp_path, monkeypatch, windows):
    args = retake(tmp_path, monkeypatch, windows, {})
    partial = windows == [3]
    replies_before = [dict(windowQuotes=[dict(window=3, quote=OLD)]), dict(edits=[OTHER])] if partial else []
    calls = replies(monkeypatch, [*replies_before, dict(edits=[EDIT]), dict(action="确认提交", reason="落实")])
    for _ in range(2):
        assert h3rework.confirmed_rework(*args) == ORIGINAL.replace(OLD, NEW)
    assert [r.purpose for r in calls] == ((["prompt_scope", "revise"] if partial else []) +
                                          ["revise", "prompt_confirmation"])


def test_h3_authorized_quotes_follow_candidate_and_narrow_on_return(tmp_path, monkeypatch):
    args = retake(tmp_path, monkeypatch, [2, 3], dict(promptQuote=CAT, windowQuotes=[
        dict(window=2, quote=CAT), dict(window=3, quote=OLD)]))
    again = "The scooter stops."
    calls = replies(monkeypatch, [dict(edits=[OTHER, EDIT]),
        dict(action="退回补修", reason="只修第三窗口", repairShots=[2], repairWindows=[3]),
        dict(edits=[dict(OTHER, before=OTHER["after"], after="the cat slips.")]),
        dict(edits=[dict(EDIT, before=NEW, after=again)]), dict(action="确认提交", reason="已落实")])
    with pytest.raises(h3rework.WriterRevisionError, match="退回"):
        h3rework.confirmed_rework(*args)
    assert h3rework.confirmed_rework(*args) == ORIGINAL.replace(CAT, OTHER["after"]).replace(OLD, again)
    assert [r.purpose for r in calls] == ["revise", "prompt_confirmation", "revise", "revise", "prompt_confirmation"]
    assert '"allowedWindows":[3]' in calls[2].prompt


def test_missing_frame_locates_both_actions_in_one_decision_and_only_retries_the_returned_one(join_case, monkeypatch):
    args, _ = join_case
    first, second = "The cat sits on <Subject 3>.", "It pulls the case."
    one = dict(shot=2, before=first, after="The cat sits beside <Subject 3>.")
    two = dict(shot=2, before=second, after="It lifts the case.")
    decision = dict(action="局部调整本段", shots=[2, 3], reason="缺帧", change="改坐姿和拿箱动作",
                    windowQuotes=[dict(window=2, quote=first), dict(window=3, quote=second)])
    bad = dict(one, before=one["after"], after="The cat leaves.")
    good = dict(two, before=two["after"], after="It grips the case.")
    calls = replies(monkeypatch, [decision, dict(edits=[one, two]),
        dict(action="退回补修", reason="只修拿箱动作", repairWindows=[3]),
        dict(edits=[bad]), dict(edits=[good]), dict(action="确认提交", reason="落实")])
    with pytest.raises(h3rework.WriterRevisionError, match="退回"):
        videojoin.resolve_missing(*args)
    expected = bindings.CLEAN.replace(first, one["after"]).replace(second, good["after"])
    for _ in range(2):
        assert videojoin.resolve_missing(*args) == expected
    assert [r.purpose for r in calls] == ["continuity_resolution", "revise", "prompt_confirmation",
                                          "revise", "revise", "prompt_confirmation"]
    assert '"allowedWindows":[3]' in calls[3].prompt
    folder = next((args[3]/"missing-continuity").iterdir())
    completed = folder/"resolved.json"
    saved = json.loads(completed.read_bytes())
    completed.write_bytes(canonical(dict(saved, prompt=expected.replace("The cart stops", "The cart moves"))))
    with pytest.raises(ValueError, match="点名"):
        videojoin.resolve_missing(*args)
    assert len(calls) == 6


def test_missing_frame_bad_anchor_is_corrected_before_writing_and_stale_feedback_cannot_expand(join_case, monkeypatch):
    args, _ = join_case
    old = "It pulls the case."
    decision = dict(action="局部调整本段", shots=[3], reason="缺帧", change="修拿箱动作",
                    windowQuotes=[dict(window=3, quote=old)])
    calls = replies(monkeypatch, [
        dict(decision, windowQuotes=[dict(window=3, quote="The cart stops")]), decision,
        dict(edits=[dict(shot=2, before=old, after="It lifts the case.")]),
        dict(action="退回补修", reason="拿稳", repairWindows=[3])])
    with pytest.raises(videoreview.MediaCallError):
        videojoin.resolve_missing(*args)
    with pytest.raises(h3rework.WriterRevisionError, match="退回"):
        videojoin.resolve_missing(*args)
    path = next((args[3]/"missing-continuity").glob("*/feedback.json"))
    saved = json.loads(path.read_bytes())
    for change in [dict(repairWindows=[2]), dict(candidate=saved["candidate"].replace("sits", "runs"))]:
        path.write_bytes(canonical(dict(saved, **change)))
        with pytest.raises(ValueError, match="点名|范围"):
            videojoin.resolve_missing(*args)
    assert [r.purpose for r in calls] == ["continuity_resolution", "continuity_resolution",
                                          "revise", "prompt_confirmation"]


def test_review_quote_must_correspond_to_selected_shot(tmp_path, monkeypatch):
    out, calls = review_fixture(tmp_path, monkeypatch, [rework(OLD), rework("The door opens.")])
    path = tmp_path / "交接来源/制作方案.json"
    path.write_bytes(canonical(dict(shots=BOARD)))
    manifest = tmp_path / "manifest.json"
    doc = json.loads(manifest.read_bytes())
    doc["files"]["交接来源/制作方案.json"] = file_sha256(path)
    manifest.write_bytes(canonical(doc))
    trial = out / "trial.json"
    trial.write_bytes(canonical(dict(json.loads(trial.read_bytes()), prompt=ORIGINAL)))
    for _ in range(2):
        decision = videosegment.review(tmp_path, "d", "A", out)["visualReview"]
        assert decision["diagnosis"]["promptQuote"] == "The door opens."
    assert [r.purpose for r in calls] == ["video_review", "video_decision", "video_decision"]


@pytest.mark.parametrize("prefix", ["参考第一段，", "不要改第一段，", "对照 A，"])
def test_reference_is_not_an_edit_target(prefix):
    assert filmedit.replan_targets(None, None, None, prefix+"只改第二段", ["A", "B"]) == ["B"]


def test_named_source_volume_preserves_the_requested_action_and_value():
    named = [dict(segment="combo", source="seg-06", startMs=14000, endMs=25000)]
    op = dict(action="source_db", segment="seg-02", value=-3)
    assert filmedit.bind_director_targets([op], named, [dict(id="combo", displayId="seg-02")]) == [
        dict(op, segment="combo")]


def test_partial_source_replan_keeps_effects_and_checks_cached_plan(tmp_path, monkeypatch):
    from workbench import bundledfinecut as cut
    base = dict(summary="两段合写", cuts=[dict(segment="G", start=0, end=10, speed=1, note="原剪点")],
                musicBreaks=[dict(segment="G", start=6, end=7)], events=[dict(segment="G", second=8, name="撞击")],
                reframes=[dict(segment="G", start=8, end=9, zoom=2, x=.5, y=.5)],
                cutaways=[dict(segment="G", start=7, end=8, sourceSegment="G", sourceStart=2)])
    windows = [dict(segment="G", source="seg-01", startMs=0, endMs=5000)]
    changes = [dict(text="只改原拍摄段 01", edits=[dict(action="replan", segment="G", value=0, sourceWindows=windows)])]
    inputs = dict(clips=[dict(segment="G", review=dict(usableStart=0, usableEnd=10))], bgmSha256="stub")
    (tmp_path/"体检").mkdir()
    for file, obj in [("segments.json", dict(segments=[dict(rough_t0=0, rough_t1=10)])),
                      ("体检/analysis.json", dict(issues=[], shots=[], contact_sheets=[])),
                      ("bgm_beats.json", dict(bpm=90, downbeats=[], duration=10)), ("outro-duration.json", 0)]:
        (tmp_path/file).write_bytes(canonical(obj))
    monkeypatch.setattr(filmedit, "script_material", lambda *_: (dict(shootingSegments=[dict(id="G")]), set()))
    monkeypatch.setattr(cut, "episode_editing_policy", lambda *_: dict(instructions=""))
    monkeypatch.setattr(cut, "episode_min_final_seconds", lambda *_: 0)
    valid = dict(base, reframes=[dict(segment="G", start=1, end=2, zoom=2, x=.5, y=.5)],
                 cutaways=[], musicBreaks=[], events=[],
                 visualChecks=[dict(before=dict(start=1, end=2), after=dict(start=1, end=2))])
    bad = dict(valid, reframes=[dict(valid["reframes"][0], start=7, end=9)])
    calls = []
    def start(req):
        calls.append(req)
        return ExecOutcome(True, structured=deepcopy(bad if len(calls) == 1 else valid))
    monkeypatch.setattr(cut, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, tmp_path))
    def draft():
        return cut.editing_plan(tmp_path, "D", tmp_path, inputs, changes, base, [dict(out0=0, out1=10)])
    saved = draft()
    assert saved["reframes"] == valid["reframes"] + base["reframes"]
    assert all(saved[key] == base[key] for key in ("musicBreaks", "events", "cutaways", "cuts"))
    assert draft() == saved and len(calls) == 2
    path = tmp_path/"expert-plan.json"
    record = json.loads(path.read_bytes())
    record["plan"]["musicBreaks"] = []
    path.write_bytes(canonical(record))
    with pytest.raises(ValueError, match="范围|窗口|未点名"):
        draft()
    assert len(calls) == 2


def test_director_chat_only_queues_target_source_audio_once(tmp_path, monkeypatch):
    from helpers import Env
    env = Env(tmp_path)
    wb = env.wb
    ep = env.full_episode(segments={"G01":[8000], "G02":[8000]})
    eid, delivery = ep["eid"], ep["delivery"]["deliveryId"]
    provider = wb.episode_view(eid)["kickoff"]["executor_plan"]["expert"]["provider"]
    basis = wb.film_chat_context(eid, "finecut", delivery)
    basis["生成段对照"] = [dict(id="G01", displayId="seg-01", sources=[dict(segment="seg-01", startMs=0, endMs=8000)]),
        dict(id="G02", displayId="seg-02", sources=[dict(segment="seg-05", startMs=0, endMs=3000),
                                                   dict(segment="seg-06", startMs=3000, endMs=8000)])]
    original = wb._film_context
    def grouped(*args):
        return dict(original(*args), 生成段对照=basis["生成段对照"])
    monkeypatch.setattr(wb, "_film_context", grouped)
    wb.executors[provider].script = [lambda r: dict(reply="修改原声", edits=[dict(action="source_db", segment="seg-02", value=-3)])]
    text = "参考原拍摄段05，只把原拍摄段06的原声降低3分贝"
    turn = wb.send_free_chat(ep["pid"], text, provider, episode_id=eid, stage="finecut", delivery_id=delivery,
                             finecut_mode="revise")
    for _ in range(2):
        wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    edits = wb.film_chat_context(eid, "finecut", delivery)["剪辑修改记录"]
    assert edits == [dict(text=text, edits=[dict(action="source_db", segment="G02", value=-3,
        sourceWindows=[dict(segment="G02", source="seg-06", startMs=3000, endMs=8000)])])]


def volume(start, end, value, source="seg-06"):
    return dict(action="source_db", segment="B", value=value,
                sourceWindows=[dict(segment="B", source=source, startMs=start, endMs=end)])


def test_remix_respects_actual_rough_offset_speed_trim_and_previous_local_gains():
    from workbench.cutwindows import remix_gains
    inputs = dict(clips=[dict(segment="A"), dict(segment="B")])
    segments = [dict(rough_t0=0), dict(rough_t0=10)]
    edit = dict(clips=[dict(segment="A", source_db=0), dict(segment="B", source_db=-1),
                       dict(segment="B", source_db=-1)])
    timeline = dict(clips=[dict(out0=0, out1=2), dict(src0=11, src1=15, out0=2, out1=4, fx=dict(speed=2)),
                           dict(src0=16, src1=18, out0=4, out1=6, fx=None)])
    def mix(prior, *ops):
        return remix_gains(inputs, prior, edit, segments, ops)
    saved, intervals = mix(timeline, volume(3000, 7000, -4))
    assert intervals == [dict(start=3, end=4, db=-3), dict(start=4, end=5, db=-3)]
    next_mix, intervals = mix(saved, volume(7000, 9000, 3, "seg-07"))
    assert intervals[-1] == dict(start=5, end=6, db=4)
    assert mix(next_mix, volume(3000, 7000, -4)) == (next_mix, intervals)
    whole, intervals = mix(next_mix, dict(action="source_db", segment="B", value=-6))
    assert not whole.get("sourceWindowOverrides")
    assert intervals == [dict(start=2, end=4, db=-5), dict(start=4, end=6, db=-5)]
    with pytest.raises(ValueError, match="没有保留"):
        mix(timeline, volume(5100, 5700, 4))
    with pytest.raises(ValueError, match="原片时间"):
        remix_gains(inputs, timeline, edit, [], [volume(3000, 7000, -4)])


def test_only_workbench_can_bind_windows_and_full_render_keeps_source_scope(tmp_path, monkeypatch):
    from jsonschema import ValidationError
    from workbench import bundledfinecut as cut
    op = volume(1000, 2000, -3)
    with pytest.raises(ValidationError):
        filmedit.operations([op], ["B"])
    with pytest.raises(ValueError):
        filmedit.operations([dict(op, segment="A")], ["A", "B"], stored=True)
    with pytest.raises(ValueError):
        filmedit.operations([volume(2000, 1000, -3)], ["B"], stored=True)
    assert filmedit.operations([op], ["B"], stored=True) == [op]
    inputs = dict(clips=[dict(segment="B", video="b", review=dict(usableStart=0, usableEnd=2))])
    change = dict(edits=[op])
    clips, _ = filmedit.timeline(inputs, [change])
    assert clips[0]["source_db"] == 0 and clips[0]["sourceGainWindows"] == [dict(op["sourceWindows"][0], db=-3)]
    monkeypatch.setattr(cut, "run_skill", lambda *_: None)
    (tmp_path/"timeline.json").write_bytes(canonical(dict(outputs=["result.mp4"])))
    plan = dict(cuts=[dict(segment="B", start=0, end=2, speed=1, note="连续")],
                dialogueDurations={}, musicBreaks=[], events=[], summary="两拍")
    cut.render_plan(tmp_path, plan, [change], 0)
    actual = json.loads((tmp_path/"edit.json").read_bytes())["clips"][0]
    assert actual["source_db"] == 0 and actual["sourceGainWindows"] == clips[0]["sourceGainWindows"]


def test_real_window_remix_preserves_every_video_packet_and_only_attenuates_second_half(tmp_path, monkeypatch):
    from array import array
    import math
    import subprocess
    from workbench import bundledfinecut as cut
    monkeypatch.setattr(cut, "episode_editing_policy", lambda *_: dict(includeBrandOutro=False))
    movie = tmp_path/"final.mp4"
    work = tmp_path/"精剪过程"
    work.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=30:d=2",
                    "-f", "lavfi", "-i", "sine=frequency=510:duration=2", "-c:v", "libx264", "-c:a", "aac",
                    "-shortest", str(movie)], check=True)
    (work/"cut_raw.mov").symlink_to(movie)
    inputs = dict(clips=[dict(segment="B", video="final.mp4")], bgm="final.mp4", bgmSha256=file_sha256(movie))
    (tmp_path/"inputs.json").write_bytes(canonical(inputs))
    revision = filmedit.revision_for(tmp_path/"inputs.json", [])
    (tmp_path/"render.json").write_bytes(canonical(dict(published=revision, state="已出片")))
    clip = dict(segment="B", source_db=0, speed=1, start=0, end=2)
    (work/"expert-plan.json").write_bytes(canonical(dict(plan=dict(cuts=[clip]))))
    (work/"edit.json").write_bytes(canonical(dict(clips=[clip], gain=-7)))
    timeline = dict(clips=[dict(src0=0, src1=2, out0=0, out1=2)], music=[], total=2)
    (work/"timeline.json").write_bytes(canonical(timeline))
    (work/"segments.json").write_bytes(canonical(dict(segments=[dict(rough_t0=0, rough_t1=2)])))
    adjusted = tmp_path/"mix.mp4"
    changes = [dict(edits=[volume(1000, 2000, -3)])]
    result = cut.render(tmp_path, "D", inputs, changes, adjusted)
    assert result["videoPacketsUnchanged"] and result["music"] == []
    def levels(path):
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path),
            "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-"])
        samples = array("h", raw)
        first, second = [sum(x*x for x in samples[i:i+24000]) for i in (12000, 60000)]
        return 10*math.log10(second/first)
    assert levels(adjusted)-levels(movie) == pytest.approx(-3, abs=.2)
    assert json.loads((work/"timeline.json").read_bytes())["clips"] == timeline["clips"]
    assert json.loads((work/"音量调整/request.json").read_bytes())["gainWindows"] == [dict(start=1, end=2, db=-3)]

