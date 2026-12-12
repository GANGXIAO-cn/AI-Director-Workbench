"""Count actual editing changes and never send a fourth manuscript to the writer."""
import os

import pytest

from workbench import bundledfinecut as cut, cuthistory, videoreview
from workbench.effectiveversions import capped_cut, cut_edition, cut_ledger
from workbench.finecutmedia import read
from workbench.storage import canonical, file_sha256, sha256_bytes


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value))


def plan(end, note):
    return dict(summary=note, events=[], musicBreaks=[],
                cuts=[dict(segment="A", start=0, end=end, speed=1, note=note)])


def test_picture_key_preserves_raw_ids_without_spending_another_slot(tmp_path):
    def register(ref, value):
        key = sha256_bytes(canonical(cut.executable(value)))
        return cut_edition(tmp_path, "round", "plan", ref, picture_key=key)
    assert register("first", plan(1, "说明一")) == 1
    assert register("same", dict(plan(1, "说明二"), events=[{"second": .4}])) == 1
    assert register("second", plan(.9, "剪掉三帧")) == 2
    assert capped_cut(tmp_path, "round") is None
    assert register("third", dict(plan(.9, "推近"), reframes=[dict(zoom=2)])) == 3
    assert register("same", plan(1, "说明二")) == 1
    assert capped_cut(tmp_path, "round") == "third"
    assert capped_cut(tmp_path, "director-edit") is None
    assert cut_ledger(tmp_path, "round")["planAliases"] == {"same": "first"}
    assert cut_edition(tmp_path, "director-edit", "plan", "same") == 1


@pytest.mark.parametrize("gap", ["", "interrupted", "no draft", "other movie", "different round", "wrong timestamp"])
def test_only_completed_encodes_with_a_proven_repeat_are_reconciled(tmp_path, gap):
    work = tmp_path / "精剪过程"
    work.mkdir()
    plans = [letter * 64 for letter in "abc"]
    movie = work / "candidate.mp4"
    movies = []
    for content, timestamp in [(b"first", 20), (b"second", 80)]:
        movie.write_bytes(content)
        os.utime(movie, (timestamp, timestamp))
        cuthistory.save(tmp_path, movie, "需返修")
        movies.append(file_sha256(movie))
    stamp, digest = plans[-1], movies[-1]
    cuthistory.lock_plan(tmp_path, stamp, "round", 3, plan(.9, "三"), [])
    cuthistory.lock_movie(tmp_path, digest, stamp, dict(clips=[]), {})
    put(work / "待核验成片.json", dict(plan=stamp, sha256=digest))
    put(work / "effective-cuts.json", dict(revision="round", plan=plans, movie=movies))
    steps = []
    for i in range(3):
        for offset, label in [(10, "写稿 AI 正在拟剪辑表"), (19, "工作台正在编码成片"), (25, "独立评审正在看成片画面")]:
            steps.append(dict(since=30*i+offset, label=label))
    if gap == "interrupted":
        steps[5]["label"] = "工作台正在检查原片与配乐"
    put(tmp_path / "work-step.json", dict(history=steps))
    times = [15, 45, 75]
    if gap == "no draft":
        times.pop()
    if gap == "wrong timestamp":
        times[1] = 51
    put(work / "expert-plan.messages.json", {str(t): {} for t in times})
    before = (work / "effective-cuts.json").read_bytes()
    for _ in range(2):
        cuthistory.reconcile_reviewed_plans(work, "new" if gap == "different round" else "round", stamp,
                                            movies[0] if gap == "other movie" else digest)
    if gap:
        assert (work / "effective-cuts.json").read_bytes() == before
        return
    ledger = cut_ledger(work, "round")
    assert ledger["plan"] == [plans[0], plans[2]] and ledger["movie"] == movies
    assert ledger["originalPlans"] == plans and ledger["planAliases"] == {plans[1]: plans[0]}
    assert cut_edition(work, "round", "plan", plans[1]) == 1
    assert cut_edition(work, "round", "plan", "next") == 3
    assert capped_cut(work, "round") == "next"


def test_saturated_round_reuses_the_reviewed_movie_before_planning(tmp_path, monkeypatch):
    work = tmp_path / "精剪过程"
    work.mkdir()
    policy = dict(includeBrandOutro=True, instructions="")
    inputs = dict(clips=[dict(segment="A", video="a")], bgm="music", bgmSha256="m")
    revision = sha256_bytes(canonical([inputs, [], policy, None]))
    approved = plan(2, "第三稿")
    stamp = sha256_bytes(canonical([inputs, [], approved, policy]))
    movie = work / "candidate.mp4"
    movie.write_bytes(b"validated film")
    digest = file_sha256(movie)
    timing = [dict(out0=0, out1=2)]
    retry = dict(reviewedVideo=digest, reviewedPlan=approved, reviewedTimeline=timing,
                 验收意见="接点还可收紧", targetSegments=["A"], targetCuts=[0])
    put(work / "专家续修.json", dict(revision=revision, retry=retry))
    put(work / "待核验成片.json", dict(plan=stamp, sha256=digest, file=movie.name))
    put(work / "timeline.json", dict(clips=timing))
    put(work / "expert-plan.json", dict(plan=plan(1, "后写的未登记稿")))
    put(work / "effective-cuts.json", dict(revision=revision, plan=["a"*64, "b"*64, stamp], movie=[digest]))
    calls = []
    monkeypatch.setattr(cut, "run_skill", lambda action, _: calls.append(action))
    monkeypatch.setattr(cut, "editing_plan", lambda *_: pytest.fail("unexpected fourth plan"))
    monkeypatch.setattr(videoreview, "verify_movie", lambda *_: pytest.fail("unexpected repeat review"))
    monkeypatch.setattr(videoreview, "validate_movie_delivery",
                        lambda path, minimum, audio: calls.append((file_sha256(path), audio)))
    output = tmp_path / "rendering.mp4"
    decision = cut.render(tmp_path, "film", inputs, [], output)
    assert calls == ["prepare", (digest, True)]
    assert decision["decision"]["action"] == "adopt" and decision["remainingIssues"]["reason"] == retry["验收意见"]
    assert file_sha256(output) == digest
    assert cuthistory.locked_cut(tmp_path, digest, stamp)["manuscript"]["plan"] == approved
    assert read(work / "expert-plan.json")["plan"] != approved
    assert cut_ledger(work, revision)["movie"] == [digest]
