"""The ordinary FFmpeg route must not order a fourth plan for a repeated movie."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from workbench import bundledfinecut, cuthistory, filmedit, videoreview, videosegment
from workbench.effectiveversions import cut_edition
from workbench.finecutmedia import read
from workbench.storage import canonical, file_sha256, sha256_bytes


@pytest.mark.parametrize("resuming", [False, True], ids=["third-plan-rejected", "resume-rejected-third"])
def test_generic_cut_releases_at_plan_cap_without_a_fourth_draft(tmp_path, monkeypatch, resuming):
    wb = SimpleNamespace(db_path=tmp_path / "fixture.sqlite")
    with sqlite3.connect(wb.db_path) as db:
        db.executescript("""
            CREATE TABLE project(id, config_id);
            CREATE TABLE episode(id, project_id);
            CREATE TABLE delivery(id, episode_id, relpath);
            CREATE TABLE finecut_edit(delivery, turn, edits);
            CREATE TABLE free_turn(id, text);
            INSERT INTO project VALUES (1, 'generic');
            INSERT INTO episode VALUES (1, 1);
            INSERT INTO delivery VALUES ('film', 1, 'handoff');
        """)
    queue = SimpleNamespace(data=tmp_path, check_dispatch=lambda _: None, is_ended=lambda _: False)
    folder = tmp_path / "finecut"
    folder.mkdir()
    source = folder / "inputs.json"
    inputs = dict(clips=[dict(segment="G01", video="source.mp4", review=dict(usableStart=0, usableEnd=70))])
    source.write_bytes(canonical(inputs))
    revision = filmedit.revision_for(source, [])
    plans = [dict(reply=f"第 {n} 稿", edits=[dict(action="trim_tail", segment="G01", value=n)])
             for n in (1, 2, 3)]
    stamps = [sha256_bytes(canonical([revision, plan["edits"], []])) for plan in plans]
    candidate = folder / "rendering.mp4"
    movies = []
    for n, content in enumerate((b"first movie", b"second movie"), 1):
        candidate.write_bytes(content)
        digest = file_sha256(candidate)
        movies.append(digest)
        cut_edition(folder, revision, "plan", stamps[n-1])
        cuthistory.lock_plan(folder, stamps[n-1], revision, n, plans[n-1], [])
        cut_edition(folder, revision, "movie", digest)
        cuthistory.save(folder, candidate, "需返修")

    # A new third manuscript can encode to the second video's exact bytes.
    issue = "G01 转身后仍有停顿"
    corrections = [dict(segment="G01", change="收紧转身后的空隙")]
    if resuming:
        cut_edition(folder, revision, "plan", stamps[2])
        cuthistory.lock_plan(folder, stamps[2], revision, 3, plans[2], [])
        cuthistory.save(folder, candidate, "需返修", issue, plan_id=stamps[2],
                        review=dict(decision=dict(action="revise", reason=issue, revisions=corrections)))
        (folder / "render.json").write_bytes(canonical(dict(
            revision=revision, state="修改受阻", error="本轮精剪已达到三份有效成果", recoveryVersion=2)))
        assert filmedit.authorize_recovery(folder)
    index = 2 if resuming else 1
    (folder / "encoded.json").write_bytes(canonical(dict(plan=stamps[index], sha256=movies[-1])))
    feedback = {"上版剪辑表": plans[index], "上版具体修改意见": issue if resuming else "G01 收紧转身",
                "revisions": corrections}
    (folder / "专家续修.json").write_bytes(canonical(dict(revision=revision, feedback=feedback)))

    calls, renders, checks = [], [], []

    def verdict(data, delivery, role, purpose, *args, **kwargs):
        calls.append(purpose)
        assert not resuming
        if purpose == "finecut_plan":
            assert calls == ["finecut_plan"]
            return dict(result=plans[2])
        if purpose == "finecut_review":
            return dict(result=dict(action="revise", reason="停顿"))
        assert purpose == "finecut_decision"
        return dict(result=dict(action="revise", reason=issue, revisions=corrections))

    def render(data, inputs, changes, output, dialogue):
        renders.append(changes[0]["edits"])
        output.write_bytes(b"second movie")

    def validate(movie, minimum, require_audio):
        assert require_audio and file_sha256(movie) == movies[-1]
        checks.append(movie)

    monkeypatch.setattr(filmedit, "render", render)
    monkeypatch.setattr(filmedit, "probe", lambda _: dict(format=dict(duration=67)))
    monkeypatch.setattr(bundledfinecut, "feedback_sheet", lambda movie, window, path: path.write_bytes(b"frame"))
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (None, {}, {}, tmp_path))
    monkeypatch.setattr(videoreview, "media_verdict", verdict)
    monkeypatch.setattr(videoreview, "validate_movie_delivery", validate)

    filmedit._advance_delivery(wb, queue, "film", source)
    status = filmedit.status(folder)
    assert status["state"] == "已出片" and status["published"] == revision
    assert status["finalReview"]["decision"]["action"] == "adopt"
    assert issue in json.dumps(status["finalReview"], ensure_ascii=False)
    assert file_sha256(folder / "final.mp4") == movies[-1]
    assert read(folder / "已采用剪辑表.json")["plan"] == plans[2]
    assert read(folder / "effective-cuts.json")["plan"] == stamps
    assert read(folder / "effective-cuts.json")["movie"] == movies
    assert all(cuthistory.playback(folder, digest) for digest in movies)
    assert checks
    assert not filmedit.authorize_recovery(folder)
    filmedit._advance_delivery(wb, queue, "film", source)
    assert calls == ([] if resuming else ["finecut_plan", "finecut_review", "finecut_decision"])
    assert renders == ([] if resuming else [plans[2]["edits"]])
