"""Stage 12 isolated continuity, no media services or episode data."""
import json
from types import SimpleNamespace

import pytest

from test_videoformats import TEXT
from workbench import h3rework as rw, videosegment, deliveryrepair

OLD = 'The "VIP" sign falls beside the "OASIS SPA" map.'
NEW = 'He holds the "OASIS SPA" map behind the "VIP" sign.'
SOURCE = TEXT.replace("The courier stops at the door.", OLD)
FRAMES = [dict(source="A", slot=i, note=n, imageHash=str(i), seconds=i / 2)
          for i, n in enumerate(["门闩", "沙发"], 3)]


def actions():
    return [dict(before=OLD, after=NEW, frameUses=["沙发"]),
            dict(before="She kneels.", after="She kneels at the bolt.", frameUses=["门闩"])]


def test_same_source_does_not_attach_everything_to_first_action():
    edits = actions()
    rw.locate_edits(SOURCE, edits)
    bound = rw.attach_frames(SOURCE, edits, FRAMES)
    assert [rw.videoformats.media_labels(e["after"]) for e in bound] == [["Image 4"], ["Image 3"]]


def test_ambiguous_source_is_not_a_frame():
    edits = actions()
    for e in edits:
        e.pop("frameUses")
        e["frameSource"] = "A"
    rw.locate_edits(SOURCE, edits)
    with pytest.raises(ValueError):
        rw.attach_frames(SOURCE, edits, FRAMES)


def test_only_unambiguous_prop_reordering():
    assert rw.apply_shot_edits(SOURCE, [dict(shot=1, before=OLD, after=NEW)]) == SOURCE.replace(OLD, NEW)


def test_explain_duplicate():
    with pytest.raises(ValueError, match="第 1 镜.*重复.*VIP"):
        rw.apply_shot_edits(SOURCE, [dict(shot=1, before=OLD, after=NEW + ' Another "VIP" sign.')])


@pytest.mark.parametrize("before,after", [
    (OLD, 'He holds the "OASIS SPA" sign behind the "VIP" map.'),
    (OLD, 'The "VIP" map covers the "OASIS SPA" sign.'),
    (OLD, 'The "VIP" sign falls.'),
    (OLD, 'The "VIP" sign falls beside the “OASIS SPA” map.'),
    ('She says "Hi" then "Bye".', 'She says "Bye" then "Hi".'),
    ('They sing "Hi" then "Bye".', 'They sing "Bye" then "Hi".'),
    ('<d>Hello</d> <d>Bye</d>', '<d>Bye</d> <d>Hello</d>'),
    ('The "A" sign faces the "B" sign.', 'The "B" sign faces the "A" sign.'),
])
def test_protected_content_stays_protected(before, after):
    with pytest.raises(ValueError, match="第 1 镜"):
        rw.apply_shot_edits(SOURCE.replace(OLD, before), [dict(shot=1, before=before, after=after)])


def test_partial_edit_cannot_change_owner_and_package_cannot_reorder():
    with pytest.raises(ValueError, match="VIP"):
        rw.apply_shot_edits(SOURCE, [dict(shot=1, before="sign falls", after="map falls")])
    errors = deliveryrepair.non_timing_edit_errors(SOURCE, SOURCE.replace(OLD, NEW), "参考标签", [])
    assert "VIP" in errors[0] and "OASIS SPA" in errors[0]


def writer(monkeypatch, responses, slot=None):
    calls = []
    def run(req):
        calls.append(req)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return SimpleNamespace(ok=True, structured=dict(edits=response))
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (
        SimpleNamespace(start=run, reads_images=False), slot or {}, {}, None))
    return calls


def test_correction_and_cache_inputs(tmp_path, monkeypatch):
    broken = actions()
    broken[0]["after"] += ' Another "VIP" sign.'
    calls = writer(monkeypatch, [broken, actions(), actions()])
    args = (tmp_path, "d", SOURCE, [])
    first = rw.compile_revision(*args, FRAMES, tmp_path)
    assert len(calls) == 2 and "重复" in calls[1].prompt and "VIP" in calls[1].prompt
    assert "Continue from Image 4. " + NEW in first
    assert "Continue from Image 3. She kneels" in first
    assert first.split("[Shot 2]")[1] == SOURCE.split("[Shot 2]")[1]
    assert rw.compile_revision(*args, FRAMES, tmp_path) == first and len(calls) == 2
    changed = [dict(FRAMES[0], imageHash="replacement"), FRAMES[1]]
    assert rw.compile_revision(*args, changed, tmp_path) == first and len(calls) == 3
    assert not list(tmp_path.rglob("trial.json"))


def test_interrupted_correction_does_not_reset_on_wake(tmp_path, monkeypatch):
    invalid = actions()
    invalid[0]["after"] = "No original text."
    slot = dict(model="mock")
    calls = writer(monkeypatch, [invalid, TimeoutError(), invalid, actions()], slot)
    args = (tmp_path, "d", SOURCE, [], FRAMES, tmp_path)
    with pytest.raises(TimeoutError):
        rw.compile_revision(*args)
    with pytest.raises(rw.WriterRevisionError, match="缺少"):
        rw.compile_revision(*args)
    for _ in range(2):
        with pytest.raises(ValueError, match="补修后仍未通过"):
            rw.compile_revision(*args)
    assert len(calls) == 3 and calls[1].prompt == calls[2].prompt
    slot["model"] = "replacement"
    assert NEW in rw.compile_revision(*args) and len(calls) == 4


def test_wrong_target_and_wrong_embedded_label():
    edits = actions()
    rw.locate_edits(SOURCE, edits)
    with pytest.raises(ValueError, match="门闩"):
        rw.attach_frames(SOURCE, edits, [dict(FRAMES[0], targetWindows=[1]), FRAMES[1]])
    edits[0]["after"] += " See Image 3."
    with pytest.raises(ValueError, match="冲突"):
        rw.attach_frames(SOURCE, edits, FRAMES)


def test_different_sources_and_same_note():
    frames = [FRAMES[0], dict(FRAMES[1], source="B", note="门闩")]
    edits = actions()
    rw.locate_edits(SOURCE, edits)
    for e, use in zip(edits, reversed(rw.frame_uses(frames))):
        e["frameUses"] = [use]
    result = rw.attach_frames(SOURCE, edits, frames)
    assert [e["after"].split(".")[0] for e in result] == ["Continue from Image 4", "Continue from Image 3"]


def test_missing_frame_renumbers_and_preserves_actual_targets(tmp_path, monkeypatch):
    from workbench import videoplan, videoreview, videojoin
    from workbench.storage import file_sha256
    from test_videoformats import WINDOWS
    src = tmp_path / "source"
    (src / "expert").mkdir(parents=True)
    (src / "result.mp4").write_bytes(b"offline")
    report = dict(visualReview=dict(usableStart=0, usableEnd=8),
                  evidence=dict(sha256=file_sha256(src / "result.mp4")))
    (src / "expert/visual-review.json").write_text(json.dumps(report))
    (src / "frame.png").write_bytes(b"fake still")
    monkeypatch.setattr(videosegment, "load_segment", lambda *_: (
        dict(prompt=SOURCE, videoProfile=dict(format="happywan"),
             refs=[dict(assetId="hero"), dict(assetId="label")]),
        dict(hero=dict(kind="image", fixedRole=True), label=dict(kind="image")), {}))
    monkeypatch.setattr(videoplan, "material", lambda *_: ({}, lambda _: {"shots": WINDOWS[::-1]}))
    monkeypatch.setattr(videoreview, "pick_source_time", lambda *_: None)
    monkeypatch.setattr(videoreview, "state_frame", lambda *a: dict(
        file="frame.png", seconds=a[2], sourceHash="src", imageHash=str(a[2])))
    missing = []
    def resolve(*a):
        missing.extend(a[5])
        return a[4]
    monkeypatch.setattr(videojoin, "resolve_missing", resolve)
    calls = writer(monkeypatch, [actions()])
    deps = [dict(source="A", slot=3, note="缺少参考", seconds=None, required=True),
            dict(FRAMES[0], slot=4, shots=["A2"]), dict(FRAMES[1], slot=5, shots=["A1"])]
    (seg, assets, _), bindings = videosegment.prepare(tmp_path, "d", "A", deps, {"A": src}, tmp_path/"round-0")
    assert [(b["plannedSlot"], b["slot"], b["targetWindows"]) for b in bindings] == [(4, 3, [2]), (5, 4, [1])]
    assert len(calls) == len(missing) == 1 and missing[0]["note"] == "缺少参考"
    assert "Continue from Image 4. " + NEW in seg["prompt"]
    assert "Continue from Image 3. She kneels" in seg["prompt"]
    assert "Image 5" not in seg["prompt"] and assets["hero"]["fixedRole"]
    assert seg["refs"][0] == dict(assetId="hero")
    assert not list(tmp_path.rglob("trial.json"))
    out = tmp_path / "round-0"
    receipt = dict(task="accepted", status="submitted", prompt=seg["prompt"])
    (out / "trial.json").write_text(json.dumps(receipt))
    prior_ledger = (out / "bindings.json").read_bytes()
    (resumed, _, _), recovered = videosegment.prepare(tmp_path, "d", "A", deps, {"A": src}, out)
    assert resumed["prompt"] == seg["prompt"] and recovered == bindings
    assert (out / "bindings.json").read_bytes() == prior_ledger
    assert len(calls) == len(missing) == 1


def test_legacy_binding_reused_only_when_unambiguous(tmp_path, monkeypatch):
    from workbench.storage import canonical, sha256_bytes
    def saved(bindings, edits):
        data = rw.revision_inputs(SOURCE, [], bindings)
        data["frameSources"] = [b["source"] for b in bindings]
        folder = tmp_path / "prompt-revisions" / sha256_bytes(canonical(data))
        folder.mkdir(parents=True)
        (folder / "edits.json").write_bytes(canonical(dict(edits=edits)))
    old = actions()
    for e in old:
        e.pop("frameUses")
        e["frameSource"] = "A"
    rw.locate_edits(SOURCE, old)
    saved(FRAMES[:1], old[1:])
    saved(FRAMES, old)
    calls = writer(monkeypatch, [actions()])
    assert "Image 3. She kneels" in rw.compile_revision(tmp_path, "d", SOURCE, [], FRAMES[:1], tmp_path)
    assert not calls
    for _ in range(2):
        assert "Image 4. " + NEW in rw.compile_revision(tmp_path, "d", SOURCE, [], FRAMES, tmp_path)
    assert len(calls) == 1


def test_missing_repair_cannot_move_a_frame_between_actions():
    from workbench import videojoin
    original = SOURCE.replace(OLD, "Continue from Image 3. " + OLD)
    moved = SOURCE.replace("She kneels.", "Continue from Image 3. She kneels.")
    with pytest.raises(ValueError, match="原动作窗口"):
        videojoin._retained_prompt(dict(prompt=moved), original, FRAMES[:1], [])


def test_h3_explicit_state_selection():
    from test_h3rework import ORIGINAL, OLD as scooter, NEW as rolling
    edits = [dict(before="The door opens.", after="The door swings.", frameUses=["门闩"]),
             dict(before=scooter, after=rolling, frameUses=["沙发"])]
    rw.locate_edits(ORIGINAL, edits)
    revised = rw.apply_shot_edits(ORIGINAL, rw.attach_frames(ORIGINAL, edits, FRAMES), slots=[3,4])
    assert "Continue from <Picture 3>. The door swings." in revised
    assert "Continue from <Picture 4>. " + rolling in revised


def test_three_frames_one_source_across_three_windows(tmp_path, monkeypatch):
    frames = [dict(source="A", slot=5, note="门外站位", imageHash="outside", targetWindows=[3]), *FRAMES]
    edits = actions() + [dict(before="The label reads “请查收”.",
                              after="Outside, the label reads “请查收”.", frameUses=["门外站位"])]
    bad = [dict(e, frameUses=[]) for e in edits]
    bad[0]["frameUses"] = ["门外站位", "沙发", "门闩"]
    calls = writer(monkeypatch, [bad, edits])
    revised = rw.compile_revision(tmp_path, "d", SOURCE, [], frames, tmp_path)
    assert len(calls) == 2 and "门外站位" in calls[1].prompt
    assert [rw.videoformats.media_labels(revised[a:b]) for _, a, b in rw.frame_windows(revised)] == [
        ["Image 4"], ["Image 3"], ["Image 5"]]
    assert "She says “谢谢”." in revised and not list(tmp_path.rglob("trial.json"))


def test_mixed_dialogue_keeps_its_position_and_speaker():
    speech = ' LEO says "Wait!".'
    assert not rw.literal_error(OLD + speech, NEW + speech, allow_props=True)
    for changed in (speech + NEW, NEW + speech.replace("LEO", "MILO"),
                    NEW + speech.replace("Wait!", "Stop!")):
        assert rw.literal_error(OLD + speech, changed, allow_props=True)


def test_no_unrelated_window_even_when_all_images_accounted_for():
    edits = actions()
    edits[1]["frameUses"] = []
    rw.locate_edits(SOURCE, edits)
    with pytest.raises(ValueError, match="超出"):
        rw.attach_frames(SOURCE, edits, [dict(FRAMES[1], targetWindows=[1])])


def test_review_cannot_move_bound_image_or_swap_labels_in_h3():
    from test_h3rework import ORIGINAL
    text = ORIGINAL.replace("The door opens.", OLD)
    with pytest.raises(ValueError, match="第 1 镜"):
        rw.apply_shot_edits(text, [dict(shot=1, before=OLD, after=NEW.replace("map", "box"))])
    first = ORIGINAL.replace("The door opens.", "The door in <Picture 3> opens.")
    second = ORIGINAL.replace("The scooter passes.", "The scooter in <Picture 3> passes.")
    with pytest.raises(ValueError, match="原动作窗口"):
        rw.check_frame_locations(first, second, FRAMES[:1])


def test_queue_does_not_dispatch_or_rewrite_exhausted_correction(tmp_path, monkeypatch):
    from workbench import videoqueue, videoplan
    queue = videoqueue.VideoQueue(tmp_path)
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"A": [], "B": []}, None))
    queue.enqueue_batch("d", [dict(segment="A", dependencies=[]), dict(segment="B", dependencies=[])])
    invalid = actions()
    invalid[0]["after"] = "Lost text."
    calls = writer(monkeypatch, [invalid, invalid])
    generated = []
    def prepare(data, delivery, segment, deps, sources, out, changes):
        assert segment == "A"
        rw.compile_revision(data, delivery, SOURCE, [], FRAMES, out.parent)
        pytest.fail("invalid correction reached video generation")
    monkeypatch.setattr(videosegment, "prepare", prepare)
    monkeypatch.setattr(videosegment, "generate", lambda *a, **kw: generated.append(a))
    def row(segment):
        with queue.db() as db:
            return dict(db.execute("SELECT * FROM job WHERE segment=?", (segment,)).fetchone())
    untouched = row("B")
    queue.execute(dict(row("A"), state="生成中"), {}, [], {})
    assert "等待自动重试" in row("A")["error"]
    queue.execute(dict(row("A"), state="生成中"), {}, [], {})
    assert row("A")["state"] == "需处理"
    queue.dispatch()
    assert row("A")["state"] == "需处理" and row("B") == untouched
    assert len(calls) == 2 and not generated and not list(tmp_path.rglob("trial.json"))


def test_invalid_use_gives_actionable_feedback_without_rewriting_other_inputs(tmp_path, monkeypatch):
    bad = actions()
    bad[1]["frameUses"] = ["不存在的画面"]
    calls = writer(monkeypatch, [bad, actions()])
    assert NEW in rw.compile_revision(tmp_path, "d", SOURCE, [], FRAMES, tmp_path)
    assert len(calls) == 2 and "第 2 条改句的承接用途无效" in calls[1].prompt
    assert calls[1].prompt.startswith(calls[0].prompt)


def test_changed_board_scope_rechecks_same_images(tmp_path, monkeypatch):
    calls = writer(monkeypatch, [actions(), actions()])
    for allowed in ([1, 2], [2]):
        frames = [dict(FRAMES[0], targetWindows=allowed), FRAMES[1]]
        for _ in range(2):
            result = rw.compile_revision(tmp_path, "d", SOURCE, [], frames, tmp_path)
            assert "Continue from Image 3. She kneels" in result
    assert len(calls) == 2


def test_legacy_unknown_api_attempt_is_never_resent_in_another_directory(tmp_path, monkeypatch):
    from workbench.storage import canonical, sha256_bytes
    from workbench.videoreview import MediaSubmissionUnknown
    legacy = rw.revision_inputs(SOURCE, [], FRAMES)
    legacy["frameSources"] = ["A", "A"]
    work = tmp_path / "prompt-revisions" / sha256_bytes(canonical(legacy)) / "work"
    work.mkdir(parents=True)
    path = work / "api-dispatch-7.json"
    old = canonical(dict(state="submitted", purpose="revise"))
    path.write_bytes(old)
    def start(req):
        assert req.workdir == work and req.attempt == 7
        return SimpleNamespace(ok=False, error_class="submission_unknown")
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (SimpleNamespace(start=start), {}, {}, None))
    with pytest.raises(MediaSubmissionUnknown):
        rw.compile_revision(tmp_path, "d", SOURCE, [], FRAMES, tmp_path)
    assert path.read_bytes() == old and not list(tmp_path.rglob("edits.json"))
