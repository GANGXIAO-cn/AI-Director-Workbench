"""Only a verified, independently archived movie makes a working copy redundant."""
import pytest

from workbench import cuthistory, finecutmedia as media
from workbench.storage import canonical, file_sha256


@pytest.fixture
def work(tmp_path):
    directory = tmp_path / media.WORK
    media.start(directory)
    return directory


def tracked_movie(work, movie):
    with media.track(work), media.generating(movie):
        movie.write_bytes(b"original")


@pytest.fixture
def candidate(work):
    movie = work / "待核验/本集_精剪_BGM.mp4"
    tracked_movie(work, movie)
    digest = file_sha256(movie)
    (work / "待核验成片.json").write_bytes(canonical(dict(file=str(movie.relative_to(work)), sha256=digest)))
    cuthistory.save(work.parent, movie, "需返修", "保留接点意见")
    return movie, work.parent / cuthistory.ARCHIVE / (digest + ".mp4")


def test_repair_missing_archive_before_releasing_duplicate(work, candidate):
    movie, archive = candidate
    archive.rename(archive.with_suffix(".moved"))
    media.finish_cleanup(work.parent)
    media.finish_cleanup(work.parent)
    assert archive.read_bytes() == b"original"
    assert not movie.exists()
    row, = cuthistory.listing(work.parent, {})
    assert (row["id"], row["state"], row["note"]) == (archive.stem, "需返修", "保留接点意见")


def test_same_size_replacement_cannot_authorize_cleanup(work, candidate):
    movie, archive = candidate
    archive.write_bytes(b"replaced")
    media.finish_cleanup(work.parent)
    assert movie.read_bytes() == b"original"
    assert archive.read_bytes() == b"replaced"


@pytest.mark.parametrize("name", [
    "待核验/本集_精剪_BGM.mp4", "待核验/本集_精剪_原声.mp4", "音轨修复/remixed.mp4", "../rendering.mp4",
])
def test_generation_ledger_alone_cannot_release_a_movie(work, name):
    movie = (work / name).resolve()
    tracked_movie(work, movie)
    media.finish_cleanup(work.parent)
    assert movie.read_bytes() == b"original"


@pytest.mark.parametrize("state", ["intact", "missing", "replaced"])
def test_previous_movie_requires_a_matching_archive(work, state):
    previous = work.parent / "上一版成片.mp4"
    previous.write_bytes(b"original")
    digest = file_sha256(previous)
    (work / "上一版记录.json").write_bytes(canonical(dict(movieSha256=digest)))
    cuthistory.save(work.parent, previous, "已交片")
    archive = work.parent / cuthistory.ARCHIVE / (digest + ".mp4")
    if state == "missing":
        archive.rename(archive.with_suffix(".moved"))
    if state == "replaced":
        archive.write_bytes(b"replaced")
    media.close_comparison(work.parent)
    if state == "replaced":
        assert previous.read_bytes() == b"original"
        assert archive.read_bytes() == b"replaced"
    else:
        assert not previous.exists()
        assert archive.read_bytes() == b"original"


def test_one_movie_can_keep_two_plans_and_all_reviews(work):
    folder = work.parent
    movie = folder / "rendering.mp4"
    movie.write_bytes(b"same picture")
    digest = file_sha256(movie)
    archive = folder / cuthistory.ARCHIVE
    for number, stamp in enumerate(("a" * 64, "b" * 64), 1):
        plan = dict(cuts=[dict(segment="G01", start=number)])
        cuthistory.lock_plan(folder, stamp, "r", number, plan, [])
        cuthistory.save(folder, movie)
        cuthistory.lock_movie(folder, digest, stamp, dict(clips=[number]), dict(gain=-number))
        for _ in range(2):
            cuthistory.save(folder, movie, "需返修", plan_id=stamp,
                            review=dict(review="独审", decision=f"返修 {number}"))
    cuthistory.save(folder, movie, "待交片", plan_id=stamp, review=dict(decision="通过"))
    assert len(list(archive.glob("*.mp4"))) == 1
    assert cuthistory.playback(folder, digest).read_bytes() == b"same picture"
    reviews = [media.read(p) for p in (archive / digest / "审核").glob("*.json")]
    assert sorted(r["review"]["decision"] for r in reviews) == sorted(["返修 1", "返修 2", "通过"])
    for number, stamp in enumerate(("a" * 64, "b" * 64), 1):
        record = cuthistory.locked_cut(folder, digest, stamp)
        assert record["manuscript"]["plan"]["cuts"][0]["start"] == number
        assert record["timeline"]["clips"] == [number] and record["edit"]["gain"] == -number
        with pytest.raises(cuthistory.ArchiveConflict):
            cuthistory.lock_plan(folder, stamp, "r", number, {"cuts": []}, [])
        with pytest.raises(cuthistory.ArchiveConflict):
            cuthistory.lock_movie(folder, digest, stamp, {"clips": []}, {})
        assert cuthistory.locked_cut(folder, digest, stamp) == record


def test_first_plan_survives_failed_encoding_and_renumbered_retry(work):
    stamp = "c" * 64
    plan = dict(edits=[], reply="原说明")
    cuthistory.lock_plan(work.parent, stamp, "r", 3, plan, [])
    cuthistory.lock_plan(work.parent, stamp, "r", 1, dict(plan, reply="只改说明"), [])
    archive = work.parent / cuthistory.ARCHIVE
    assert not list(archive.glob("*.mp4"))
    path, = (archive / "剪辑稿").glob("*.json")
    assert media.read(path) == dict(plan=plan, revision="r", number=3, changes=[])


def test_recover_reviewed_cut_ignores_unrendered_working_plan(work):
    folder = work.parent
    movie = work / "待核验/本集_精剪_BGM.mp4"
    tracked_movie(work, movie)
    digest, stamp = file_sha256(movie), "c" * 64
    plan = dict(cuts=[dict(segment="G01", end=7.37)])
    timing = [dict(out0=0, out1=7.37)]
    edit = dict(clips=plan["cuts"], gain=-7)
    retry = dict(reviewedPlan=plan, reviewedVideo=digest, reviewedTimeline=timing,
                 验收意见="衔接", independentReview=dict(reason="原意见"))
    for name, value in [
        ("待核验成片.json", dict(file=str(movie.relative_to(work)), sha256=digest, plan=stamp)),
        ("effective-cuts.json", dict(revision="r", plan=["a"*64, "b"*64, stamp], movie=["d"*64, digest])),
        ("timeline.json", dict(clips=timing)), ("edit.json", edit),
        ("expert-plan.json", dict(plan=dict(cuts=[dict(segment="G01", end=8)]))),
        ("request.json", {}), ("segments.json", {}), ("原声校验.json", {}),
    ]:
        (work / name).write_bytes(canonical(value))
    for bad in [dict(retry, reviewedVideo="d"*64), dict(retry, reviewedTimeline=[])]:
        cuthistory.preserve_reviewed_cut(work, bad, stamp, "r", [])
    cuthistory.preserve_reviewed_cut(work, retry, "a"*64, "r", [])
    assert not (folder / cuthistory.ARCHIVE).exists()
    for _ in range(2):
        cuthistory.preserve_reviewed_cut(work, retry, stamp, "r", [])
    assert cuthistory.locked_cut(folder, digest, stamp)["manuscript"]["number"] == 3
    assert not (folder / "final.mp4").exists()
    movie.rename(folder / "rendering.mp4")
    (work / "edit.json").write_bytes(canonical(dict(gain=-14)))
    frozen = media.freeze(work)
    assert frozen["expert"]["plan"] == plan and frozen["edit"] == edit
    assert frozen["timeline"]["clips"] == timing
    assert media.read(work / "expert-plan.json")["plan"] != plan


def test_old_recipe_survives_rotation_and_end(work):
    folder = work.parent
    previous, final = folder / "上一版成片.mp4", folder / "final.mp4"
    previous.write_bytes(b"old")
    final.write_bytes(b"current")
    old = dict(movieSha256=file_sha256(previous), timeline=dict(clips=[1]), revision="old")
    current = dict(movieSha256=file_sha256(final), timeline=dict(clips=[2]), revision="new")
    (work / "上一版记录.json").write_bytes(canonical(old))
    (work / media.RECIPE).write_bytes(canonical(current))
    media.remember_previous(folder, final, current)
    media.close_comparison(folder)
    for recipe in (old, current):
        digest = recipe["movieSha256"]
        assert cuthistory.playback(folder, digest)
        path, = (folder / cuthistory.ARCHIVE / digest / "交片").glob("*.json")
        assert media.read(path)["recipe"] == recipe
    assert not previous.exists() and final.read_bytes() == b"current"


def test_gain_only_uses_published_cuts_even_with_a_later_working_draft(work, monkeypatch):
    from workbench import bundledfinecut as cut
    from workbench.filmedit import revision_for

    folder = work.parent
    inputs = dict(clips=[dict(segment="G01", video="source")], bgm="score", bgmSha256="score")
    (folder / "inputs.json").write_bytes(canonical(inputs))
    revision = revision_for(folder / "inputs.json", [])
    final = folder / "final.mp4"
    final.write_bytes(b"published")
    original = dict(revision=revision, movieSha256=file_sha256(final), expert=dict(plan=dict(cuts=["old"])),
                    timeline=dict(total=2, clips=[dict(out0=0, out1=2)], music=[]),
                    edit=dict(gain=-7, clips=[dict(segment="G01", source_db=0)]))
    (work / media.RECIPE).write_bytes(canonical(original))
    (folder / "render.json").write_bytes(canonical(dict(state="已出片", published=revision)))
    for name in ("expert-plan.json", "edit.json", "timeline.json"):
        (work / name).write_bytes(canonical(dict(plan=dict(cuts=["new"]), clips=[])))
    calls = []
    def mix(action, where):
        calls.append(action)
        request = media.read(where / "request.json")
        assert request["bodySeconds"] == 2 and request["gainWindows"] == [dict(start=0, end=2, db=-3)]
        (where / "result.json").write_bytes(canonical(dict(videoPacketsUnchanged=True)))
        (where / "remixed.mp4").write_bytes(b"new mix")
    monkeypatch.setattr(cut, "episode_editing_policy", lambda *_: dict(includeBrandOutro=False))
    monkeypatch.setattr(cut, "run_skill", mix)
    changes = [dict(edits=[dict(action="source_db", segment="G01", value=-3)])]
    candidate = folder / "rendering.mp4"
    result = cut.render(folder, "delivery", inputs, changes, candidate)
    frozen = media.freeze(work, audio_only=result["videoPacketsUnchanged"])
    assert calls == ["remix"]
    assert frozen["expert"] == original["expert"] and frozen["edit"] == original["edit"]
    assert frozen["timeline"] == dict(original["timeline"], bgm_gain_db=-7, sourceGainOverrides={"G01": -3})
    media.stage_publication(folder, candidate, dict(published="next", finalReview=result), frozen)
    assert media.finish_publication(folder)
    for content, recipe in [(b"published", original), (b"new mix", media.recipe(work))]:
        digest = recipe["movieSha256"]
        assert cuthistory.playback(folder, digest).read_bytes() == content
        record, = (folder / cuthistory.ARCHIVE / digest / "交片").glob("*.json")
        assert media.read(record)["recipe"] == recipe
