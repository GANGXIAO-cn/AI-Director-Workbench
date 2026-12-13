import json
from types import SimpleNamespace

import pytest

from workbench import videoreview, videosegment
from workbench.bundledfinecut import FeedbackMismatch
from workbench.executors.base import ExecOutcome
from workbench.storage import canonical, file_sha256


@pytest.mark.parametrize("missing", [False, True])
def test_story_readability_in_both_review_roles_and_stages(tmp_path, monkeypatch, missing):
    out = tmp_path / "round-0"
    out.mkdir()
    video = out / "result.mp4"
    video.write_bytes(b"mock")
    (out / "trial.json").write_bytes(canonical(dict(status="downloaded", sha256=file_sha256(video))))
    folder = tmp_path / "交接来源"
    folder.mkdir()
    (folder / "剧本.json").write_bytes(canonical(dict(shootingSegments=[
        dict(id="before", action="经过大厅", endState="已认出自己的行李"),
        dict(id="A", action="抓箱受阻", endState="箱子卡住"),
        dict(id="after", endState="同伴赶来帮忙"),
    ])))
    (folder / "制作方案.json").write_bytes(canonical(dict(shots=[dict(id="S", segment="A", action="抓箱")])))
    (tmp_path / "manifest.json").write_bytes(canonical(dict(
        files={str(p.relative_to(tmp_path)): file_sha256(p) for p in folder.iterdir()})))
    calls = []
    reason = "2秒箱子直接消失，丢失受阻情节，前后无法接上" if missing else "抓箱受阻清楚，爪子位置略有不同"
    def frames(video, work, **kw):
        sheet = work / "frames-1.jpg"
        sheet.write_bytes(b"image")
        return dict(format=dict(duration=4)), [0, 2], [sheet]
    def start(req):
        calls.append(req.purpose)
        assert "不逐帧挑错" in req.prompt and "核心情节" in req.prompt
        assert req.images
        if req.purpose in ("video_review", "video_decision"):
            assert videoreview.SEGMENT_REVIEW in req.prompt
            assert "已认出自己的行李" in req.prompt and "同伴赶来帮忙" in req.prompt
            assert "经过大厅" not in req.prompt
        else:
            assert "episodeOutcomes" not in req.prompt
        if req.purpose == "video_review":
            result = dict(decision="局部返工" if missing else "采用", reason=reason, observations=[reason],
                usableStart=0, usableEnd=4, stateSecond=None, affectedShots=[1] if missing else [],
                localChange="补清抓箱受阻" if missing else "")
        elif req.purpose == "video_decision":
            result = dict(action="局部返工" if missing else "采用", reason=reason, useIndependentShots=missing)
        else:
            result = dict(action="revise" if missing else ("pass" if req.purpose=="finecut_review" else "adopt"),
                          reason=reason)
        return ExecOutcome(True, structured=result)
    executor = SimpleNamespace(reads_images=True, start=start)
    monkeypatch.setattr(videoreview, "frame_sheets", frames)
    monkeypatch.setattr(videosegment, "episode_expert", lambda *a: (executor, {}, {}, tmp_path))
    reviewed = videosegment.review(tmp_path, "d", "A", out)
    assert reviewed["evidence"]["brief"]["episodeOutcomes"] == [
        dict(id="before", endState="已认出自己的行李"), dict(id="after", endState="同伴赶来帮忙"),
    ]
    result = reviewed["visualReview"]
    assert result["affectedShots"] == ([1] if missing else [])
    args = tmp_path, "d", video, tmp_path / "review", {}
    if missing:
        with pytest.raises(FeedbackMismatch):
            videoreview.verify_movie(*args)
    else:
        assert videoreview.verify_movie(*args)["decision"]["action"] == "adopt"
    assert calls == ["video_review", "video_decision", "finecut_review", "finecut_decision"]


def test_segment_review_resume_with_legacy_or_changed_story_context():
    legacy = dict(script=[dict(id="B", action="看向窗外")], shots=[])
    current = dict(legacy, episodeOutcomes=[dict(id="A", endState="已找到失物")])
    changed = dict(legacy, episodeOutcomes=[dict(id="A", endState="仍未找到失物")])
    assert videoreview._same_review_brief(legacy, current)
    assert videoreview._same_review_brief(current, current)
    assert not videoreview._same_review_brief(current, changed)
    assert not videoreview._same_review_brief(current, legacy)
