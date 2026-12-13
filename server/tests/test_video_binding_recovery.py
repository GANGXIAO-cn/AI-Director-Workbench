"""Isolated stage 12 continuity replacements and interrupted local repairs."""
import json
from types import SimpleNamespace

import pytest

from workbench import h3rework, videojoin, videoplan, videoreview, videosegment
from workbench.storage import canonical, file_sha256


PROMPT = """subject_definitions:
<Subject 1> is a cart from <Picture 1>, with silver rails.
<Subject 3> is a bear from <Picture 2>, with a blue belly.

summary:
A cart and a bear.

retention_analysis:
<Subject 1> (appears in [Shot 1]): silver.
<Subject 3> (appears in [Shot 2]): plush.

detailed_description:
[Shot 1] The cart stops. The sign reads "15".
[Shot 2] The cat sits on <Subject 3>. It pulls the case.

overall_soundscape:
Wheels."""
BOUND = PROMPT.replace("The cart stops.", "The cart stops as in <Picture 2>.")
CLEAN = BOUND.replace(" from <Picture 2>", "")


@pytest.fixture
def case(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "expert").mkdir(parents=True)
    (source / "result.mp4").write_bytes(b"source")
    (source / "frame.png").write_bytes(b"cart")
    report = dict(visualReview=dict(usableStart=0, usableEnd=3),
                  evidence=dict(sha256=file_sha256(source / "result.mp4")))
    (source / "expert/visual-review.json").write_bytes(canonical(report))
    docs = {"交接来源/制作方案.json": dict(shots=[
        dict(id="first", segment="B", order=1), dict(id="second", segment="B", order=2),
        dict(id="last", segment="B", order=3, continuation="same")]),
        "交接来源/剧本.json": dict(shootingSegments=[dict(id="B")])}
    slots = [dict(name="cart"), dict(name="bear")]
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"B": slots}, docs.__getitem__))
    monkeypatch.setattr(videosegment, "load_segment", lambda *_: (
        dict(prompt=PROMPT, refs=[dict(assetId=k) for k in ("cart", "bear")]),
        {k: dict(kind="image", name=k) for k in ("cart", "bear")}, {}))
    monkeypatch.setattr(videoreview, "state_frame", lambda *args: dict(
        file="frame.png", seconds=1, sourceHash="src", imageHash="new"))
    monkeypatch.setattr(videoreview, "pick_source_time", lambda *_: None)
    calls = []
    def start(req):
        calls.append(req.purpose)
        assert req.purpose == "revise"
        return SimpleNamespace(ok=True, structured=dict(edits=[
            dict(shot=1, before="The cart stops.", after="The cart stops as in <Picture 2>.")]))
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    binding = dict(source="A", slot=2, note="沿用车斗", imageHash="new", seconds=1, replaced="bear")
    missing = dict(source="A", slot=1, note="case", reason="来源原片未辨清所需状态")
    args = (tmp_path, "d", "B", tmp_path / "round-0", BOUND, [missing], {"A": source}, [binding])
    return args, calls


def test_replacement_detaches_only_displaced_definition_and_reuses_writer(case):
    args, calls = case
    for _ in range(2):
        (seg, assets, _), bindings = videosegment.prepare(*args[:3], args[-1], args[-2], args[3])
        assert seg["prompt"] == CLEAN
        assert seg["refs"][1]["assetId"] == "new" and "new" in assets
        assert bindings[0]["replaced"] == "bear"
    assert calls == ["revise"]


def decisions(monkeypatch, calls):
    def verdict(data, delivery, role, purpose, folder, prompt, schema, **kwargs):
        calls.append(purpose)
        if purpose == "continuity_resolution":
            return dict(result=dict(action="局部调整本段", shots=[2, 3], change="修正抓点", reason="落点不清"))
        assert purpose == "prompt_confirmation"
        return dict(result=dict(action="退回补修", reason="只修抓点", repairWindows=[3]))
    monkeypatch.setattr(videoreview, "media_verdict", verdict)


def test_resume_old_over_limit_uses_last_draft_without_dispatch(case, monkeypatch):
    args, calls = case
    # Reconstruct the pre-upgrade key from the original, unmodified handoff.
    material = {}
    def capture(*a, **kw):
        material.update(json.loads(a[5].split("\n", 1)[1]))
        raise InterruptedError
    monkeypatch.setattr(videoreview, "media_verdict", capture)
    with pytest.raises(InterruptedError):
        videojoin.resolve_missing(*args)
    from workbench.storage import sha256_bytes
    material["prompt"] = BOUND
    folder = args[3] / "missing-continuity" / sha256_bytes(canonical(material))
    folder.mkdir(parents=True, exist_ok=True)
    last = BOUND.replace("on <Subject 3>", "between the ears").replace("pulls", "lifts")
    record = dict(attempt=7, reason="仅删除 <Subject 3> 定义里的 from <Picture 2>", candidate=last)
    (folder / "feedback.json").write_bytes(canonical(record))
    def unexpected(*a, **kw):
        pytest.fail("over-limit recovery must not send another model request")
    monkeypatch.setattr(videoreview, "media_verdict", unexpected)
    for _ in range(2):
        assert videojoin.resolve_missing(*args) == last.replace(" from <Picture 2>", "")
    assert json.loads((folder / "feedback.json").read_bytes()) == record
    assert not calls


def test_missing_repairs_inherit_latest_and_stop_at_three(case, monkeypatch):
    args, calls = case
    decisions(monkeypatch, calls)
    drafts = []
    def revise(data, delivery, source, changes, *a, **kw):
        if drafts:
            assert "last 对应提示词第 2 镜" in changes[0] and "second 对应" not in changes[0]
            assert "只修抓点" in changes[0]
        drafts.append(source)
        return source.replace("pulls", "firmly pulls")
    monkeypatch.setattr(h3rework, "compile_revision", revise)
    for _ in range(2):
        with pytest.raises(h3rework.WriterRevisionError):
            videojoin.resolve_missing(*args)
    result = videojoin.resolve_missing(*args)
    assert drafts == [CLEAN.replace("pulls", "firmly " * i + "pulls") for i in range(3)]
    assert result == CLEAN.replace("pulls", "firmly " * 3 + "pulls")
    assert videojoin.resolve_missing(*args) == result
    assert calls == ["continuity_resolution", "prompt_confirmation", "prompt_confirmation"]
    assert len(drafts) == 3


def test_duplicate_draft_is_not_reviewed_twice(case, monkeypatch):
    args, calls = case
    decisions(monkeypatch, calls)
    def revise(*a, **kw):
        return CLEAN.replace("pulls", "lifts")
    monkeypatch.setattr(h3rework, "compile_revision", revise)
    with pytest.raises(h3rework.WriterRevisionError):
        videojoin.resolve_missing(*args)
    assert videojoin.resolve_missing(*args) == CLEAN.replace("pulls", "lifts")
    assert calls.count("prompt_confirmation") == 1


def test_shared_scope_requires_specific_expert_link_and_preserves_other_words(case, monkeypatch):
    args, calls = case
    shared = BOUND.replace("The cart stops", "The cart carrying <Subject 3> stops")
    args = (*args[:4], shared, *args[5:])
    assert h3rework.sync_replaced_refs(shared, args[-1]) == shared
    with pytest.raises(ValueError):
        h3rework.sync_replaced_refs(shared, args[-1], detach=["<Subject 1> from <Picture 1>"])
    def verdict(data, delivery, role, purpose, folder, prompt, schema, **kw):
        calls.append(purpose)
        if purpose == "continuity_resolution":
            return dict(result=dict(action="局部调整本段", shots=[2], change="抓牢", reason="落点"))
        choices = schema["properties"]["detach"]["items"]["enum"]
        assert choices == ["<Subject 3> from <Picture 2>"]
        return dict(result=dict(action="确认提交", reason="只解除玩偶引用", detach=choices))
    monkeypatch.setattr(videoreview, "media_verdict", verdict)
    monkeypatch.setattr(h3rework, "compile_revision", lambda *a, **kw: a[2].replace("pulls", "lifts"))
    result = videojoin.resolve_missing(*args)
    assert result == shared.replace(" from <Picture 2>", "").replace("pulls", "lifts")
    assert calls == ["continuity_resolution", "prompt_confirmation"]


def test_appends_unchanged_slots_and_quoted_references_are_untouched(case):
    args, _ = case
    assert h3rework.sync_replaced_refs(BOUND, [dict(slot=2, replaced="")]) == BOUND
    assert h3rework.sync_replaced_refs(BOUND, [dict(slot=1, replaced="cart")]) == BOUND
    quoted = BOUND.replace("as in <Picture 2>.", 'beside the sign "<Picture 2>".')
    assert h3rework.sync_replaced_refs(quoted, args[-1]) == quoted
    assert h3rework.sync_replaced_refs(CLEAN, args[-1]) == CLEAN


def test_changed_frame_invalidates_resolution_but_retry_reuses_it(case, monkeypatch):
    args, calls = case
    def verdict(*a, **kw):
        calls.append(a[3])
        return dict(result=dict(action="沿用本段输入", shots=[], change="", reason="可接"))
    monkeypatch.setattr(videoreview, "media_verdict", verdict)
    for image in ("same", "same", "different"):
        args[-1][0]["imageHash"] = image
        assert videojoin.resolve_missing(*args) == CLEAN
    assert calls == ["continuity_resolution", "continuity_resolution"]


def test_failed_writer_correction_preserves_valid_draft(case, monkeypatch):
    args, calls = case
    decisions(monkeypatch, calls)
    def revise(*a, **kw):
        if kw["assignment"]["feedback"]:
            raise h3rework.WriterRevisionError("补正仍失败")
        return CLEAN.replace("pulls", "lifts")
    monkeypatch.setattr(h3rework, "compile_revision", revise)
    with pytest.raises(h3rework.WriterRevisionError):
        videojoin.resolve_missing(*args)
    for _ in range(2):
        assert videojoin.resolve_missing(*args) == CLEAN.replace("pulls", "lifts")
    assert calls == ["continuity_resolution", "prompt_confirmation"]
