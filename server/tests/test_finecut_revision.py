"""Local expert repairs must be bound to the movie actually reviewed."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from workbench import bundledfinecut as cut, finecutrevision, videoreview
from workbench.executors.base import ExecOutcome
from workbench.storage import canonical, file_sha256, sha256_bytes


def shot(segment, start, end):
    return dict(segment=segment, start=start, end=end, speed=1, note="原镜头")


CUTS = [shot("A", 0, 6.5), shot("A", 7.05, 8), shot("B", 0, 2.1), shot("B", 2.25, 4), shot("C", 0, 2)]
EDGES = [0, 6.4333, 7.3667, 9.4667, 11.2, 13.2]
TIMELINE = [dict(out0=a, out1=b, src0=a, src1=b, fx=None) for a, b in zip(EDGES, EDGES[1:])]
FIRST = dict(segment="A", start=6.50, end=7.10, change="换成空镜")
SECOND = dict(segment="A", start=7.31, end=8, change="修正接点两侧")


def instruction(*items):
    return dict(revisions=list(items), reviewedPlan=dict(cuts=CUTS), reviewedTimeline=TIMELINE,
                targetSegments=["A"], 验收意见="原意见")


def test_scope_requires_the_same_instruction_to_cross_the_join():
    first = instruction(FIRST)
    locate = finecutrevision.selected_cuts
    assert locate(first) == [1]
    assert locate(instruction(SECOND), first) == [1, 2]
    assert locate(instruction(dict(SECOND, start=7.3667, end=7.3667)), first) == [1, 2]
    assert locate(instruction(dict(SECOND, end=7.3667)), first) == [1]
    assert locate(instruction(dict(segment="A")), first) == [1]
    for items in ([dict(SECOND, start=7.37)], [FIRST, dict(segment="B")], [SECOND, dict(segment="C")],
                  [dict(SECOND, end=11.21)], [dict(segment="C", start=7.31, end=8)]):
        with pytest.raises(ValueError, match="超出"):
            locate(instruction(*items), first)


def test_only_open_shots_accept_effects_and_sound_changes():
    retry = instruction(SECOND)
    retry["targetCuts"] = [1, 2]
    fixed = dict(segment="B", second=2.25, name="保留")
    original = dict(segment="A", start=1, end=2, zoom=2, x=.5, y=.5)
    retry["reviewedPlan"].update(events=[fixed], reframes=[original])
    replacement = dict(segment="B", start=0, end=1, sourceSegment="A", sourceStart=0)
    plan = dict(cuts=[dict(CUTS[0], speed=2), *CUTS[1:3], dict(CUTS[3], end=3)],
                events=[dict(fixed, name="越界")], reframes=[dict(original, zoom=3)], cutaways=[replacement])
    finecutrevision.merge_shots(plan, retry, ["A", "B", "C"])
    assert plan["cuts"] == CUTS
    assert plan["events"] == [fixed] and plan["reframes"] == [original]
    assert plan["cutaways"] == [replacement] and plan["reviewCuts"] == [1, 2]
    assert plan["lockedClips"]["A"][0]["src1"] == 6.4333
    assert plan["lockedClips"]["A"][1] is plan["lockedClips"]["B"][0] is None
    with pytest.raises(ValueError, match="锁定"):
        finecutrevision.merge_shots(dict(cuts=[shot("A", 6, 7.8)]), retry, ["A", "B", "C"])


def test_legacy_local_receipt_requires_same_movie_timeline_and_review(tmp_path):
    folder = tmp_path / "成片复核"
    folder.mkdir()
    movie = tmp_path / "test.mp4"
    movie.write_bytes(b"old review")
    image = folder / "local.jpg"
    image.write_bytes(b"review frame")
    digest = file_sha256(movie)
    windows = [dict(start=t["out0"], end=t["out1"]) for t in TIMELINE[:2]]
    context = dict(cutRevision="r", cuts=CUTS[:2], reviewWindows=windows)
    review = dict(action="revise", reason="衔接")
    prompt = "专家核对" + json.dumps([dict(video=digest, context=context), review])
    schema = videoreview.finecut_decision_schema(["adopt", "revise"], ["A"])
    basis = sha256_bytes(canonical([{}, prompt, schema, [file_sha256(image)]]))
    result = dict(action="revise", reason="接点", revisions=[SECOND])
    plan = dict(cuts=CUTS, summary="保留")
    state = dict(revision="r", retry=instruction(FIRST))
    for path, obj in [
        (tmp_path / "expert-plan.json", dict(plan=plan)),
        (tmp_path / "timeline.json", dict(clips=TIMELINE)),
        (tmp_path / "待核验成片.json", dict(file=movie.name, sha256=digest, plan="p")),
        (folder / "frames.json", dict(images=[image.name], windows=windows, video=digest)),
        (folder / "finecut_review.json", dict(result=review)),
        (folder / "finecut_decision.json", dict(basis=basis, result=result, selection={})),
        (folder / "finecut_decision-rule-input.json", dict(basis=basis, prompt=prompt)),
    ]:
        path.write_bytes(canonical(obj))
    def recover(stamp="p"):
        return finecutrevision.saved_local_decision(tmp_path, state, lambda _: stamp)
    assert recover() == (plan, result, review, digest)
    assert recover("new inputs") is None
    image.write_bytes(b"other frame")
    assert recover() is None
    image.write_bytes(b"review frame")
    movie.write_bytes(b"new movie")
    assert recover() is None
    movie.write_bytes(b"old review")
    (tmp_path / "timeline.json").write_bytes(canonical(dict(clips=[dict(TIMELINE[0], out1=5), *TIMELINE[1:]])))
    assert recover() is None


def test_unchanged_picture_returns_to_expert_then_resumes_at_both_shots(tmp_path, monkeypatch):
    work = tmp_path / "精剪过程"
    (work / "体检").mkdir(parents=True)
    (work / "交接来源").mkdir()
    clips = [dict(segment=s, video=s, review=dict(usableStart=0, usableEnd=8)) for s in "ABC"]
    inputs = dict(clips=clips, bgm="music", bgmSha256="bgm")
    for name, data in [
        ("交接来源/剧本.json", dict(shootingSegments=[dict(id=s) for s in "ABC"])),
        ("segments.json", dict(segments=[dict(rough_t0=i*8, rough_t1=i*8+8) for i in range(3)])),
        ("体检/analysis.json", dict(issues=[], shots=[], contact_sheets=[])),
        ("bgm_beats.json", dict(bpm=90, downbeats=[], duration=24)),
        ("outro-duration.json", 0),
    ]:
        (work / name).write_bytes(canonical(data))
    calls = []
    rendered = []
    reviews = []
    def draft(req):
        context = json.loads(req.prompt.splitlines()[-1])
        targets = context.get("previousBaseCuts")
        calls.append(targets)
        plan = dict(summary="全片", cuts=deepcopy(CUTS), events=[], musicBreaks=[])
        if targets == CUTS[1:2]:
            plan.update(summary="按剧本保留", cuts=[dict(CUTS[1], note="只换说明")],
                        events=[dict(segment="A", second=7.2, name="声音")])
        elif targets:
            assert targets == CUTS[1:3] and context["专家指定改法"] == [SECOND]
            plan.update(cuts=[dict(CUTS[1], end=7.8), dict(CUTS[2], start=.2)], reframes=[], cutaways=[])
        return ExecOutcome(True, structured=plan)
    def encode(work, plan, *_):
        rendered.append(plan)
        movie = work / "test.mp4"
        movie.write_bytes(canonical(plan))
        (work / "timeline.json").write_bytes(canonical(dict(clips=TIMELINE)))
        return movie
    def review(data, delivery, movie, folder, context):
        reviews.append(context)
        if len(reviews) == 1:
            raise cut.FeedbackMismatch("首次退修", revisions=[FIRST], independent_review={"reason": "有穿帮"})
        return dict(decision={"reason": "两镜通过"})
    def decide(data, delivery, role, purpose, folder, prompt, schema, images):
        assert (role, purpose) == ("expert", "finecut_decision")
        assert "按剧本保留" in prompt and "换成空镜" in prompt
        assert len(rendered) == len(reviews) == 1
        return dict(result=dict(action="revise", reason="修衔接", revisions=[SECOND]))
    monkeypatch.setattr(cut, "episode_expert", lambda *_: (SimpleNamespace(start=draft), {}, {}, work))
    monkeypatch.setattr(cut, "episode_min_final_seconds", lambda *_: 0)
    monkeypatch.setattr(cut, "run_skill", lambda *_: None)
    monkeypatch.setattr(cut, "render_plan", encode)
    monkeypatch.setattr(videoreview, "verify_movie", review)
    monkeypatch.setattr(videoreview, "media_verdict", decide)
    args = (tmp_path, "film", inputs, [], tmp_path / "rendering.mp4")
    with pytest.raises(cut.FinecutRevisionPending, match="修衔接"):
        cut.render(*args)
    assert len(json.loads((work / "effective-cuts.json").read_bytes())["plan"]) == 1
    assert json.loads((work / "专家续修.json").read_bytes())["retry"]["targetCuts"] == [1, 2]
    cut.render(*args)
    assert calls == [None, CUTS[1:2], CUTS[1:3]]
    assert len(rendered) == len(reviews) == 2
    assert reviews[-1]["cuts"] == rendered[-1]["cuts"][1:3]
    assert [r["id"] for r in reviews[-1]["script"]["shootingSegments"]] == ["A", "B"]
    assert [i for i, (a, b) in enumerate(zip(CUTS, rendered[-1]["cuts"])) if a != b] == [1, 2]
