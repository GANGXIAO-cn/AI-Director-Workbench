"""Check what the model actually receives, including nested objects and old receipts."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import validate

from test_h3rework import NEW, OLD, ORIGINAL, frozen_board, prior_submission
from workbench import bundledfinecut, filmedit, h3rework, videoreview, videosegment
from workbench.bundledfinecut import FeedbackMismatch
from workbench.executors.base import ExecOutcome
from workbench.storage import canonical, sha256_bytes


def missing_fields(schema, path="$"):
    if "properties" in schema:
        assert schema.get("additionalProperties") is False
        for name in schema["properties"].keys() ^ set(schema.get("required", [])):
            yield f"{path}.{name}"
        for name, field in schema["properties"].items():
            yield from missing_fields(field, f"{path}.{name}")
    if "items" in schema:
        yield from missing_fields(schema["items"], path + "[]")


@pytest.fixture
def wire(monkeypatch):
    calls, replies = [], []

    def start(req):
        calls.append(req)
        purpose, result = replies.pop(0)
        assert req.purpose == purpose
        if isinstance(result, ExecOutcome):
            return result
        assert sorted(missing_fields(req.schema)) == []
        validate(result, req.schema)
        return ExecOutcome(True, structured=result)

    executor = SimpleNamespace(strict_schema=True, reads_images=True, start=start)
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (executor, {}, {}, None))
    return calls, replies


def test_rework_reuses_saved_draft_and_narrows_to_named_shot(tmp_path, monkeypatch, wire):
    calls, replies = wire
    out = tmp_path / "round-1"
    prior_submission(tmp_path / "round-0", ORIGINAL)
    frozen_board(tmp_path, monkeypatch, [dict(id=str(i), segment="A", order=i) for i in (1, 2)])
    args = (tmp_path, "d", "A", out, "[Shot 1] [Shot 2] 调整开门和停车动作", [])
    replies.extend([
        ("revise", dict(edits=[dict(before="The door opens.", after="The red door opens."), dict(before=OLD,after=NEW)])),
        ("prompt_confirmation", ExecOutcome(False, error_class="network", diagnostic="offline")),
    ])
    with pytest.raises(videoreview.MediaCallError, match="offline"):
        h3rework.confirmed_rework(*args)
    draft, = (tmp_path / "prompt-revisions").glob("*/edits.json")
    saved = draft.read_bytes()
    assert [item["shot"] for item in json.loads(saved)["edits"]] == [1, 2]
    replies.extend([
        ("prompt_confirmation", dict(action="退回补修", reason="仅改停车动作", repairShots=[2],
                                     shotEdits=[dict(shot=2, change="车在桌边停稳")])),
        ("revise", dict(edits=[dict(before=NEW, after="The scooter stops beside the table.")])),
        ("prompt_confirmation", dict(action="确认提交", reason="已落实", repairShots=[], shotEdits=[])),
    ])
    with pytest.raises(h3rework.WriterRevisionError):
        h3rework.confirmed_rework(*args)
    assert json.loads((out / "prompt-feedback.json").read_bytes())["repairShots"] == [2]
    for _ in range(2):
        assert h3rework.confirmed_rework(*args) == ORIGINAL.replace(
            "The door opens.", "The red door opens."
        ).replace(OLD, "The scooter stops beside the table.")
    assert draft.read_bytes() == saved
    assert [r.purpose for r in calls] == [
        "revise", "prompt_confirmation", "prompt_confirmation", "revise", "prompt_confirmation"
    ]
    fields = calls[-1].schema["properties"]
    assert fields["repairShots"]["items"]["enum"] == [2]
    assert fields["shotEdits"]["items"]["properties"]["shot"]["enum"] == [2]
    assert not (out / "trial.json").exists()


@pytest.mark.parametrize("revise", [False, True])
def test_finecut_decision_closed_at_both_levels(tmp_path, monkeypatch, wire, revise):
    calls, replies = wire
    movie = tmp_path / "offline.mp4"
    movie.write_bytes(b"isolated test input")

    def fake_sheets(movie, folder, *, whole_movie):
        frame = folder / "frame.jpg"
        frame.write_bytes(b"offline frame")
        return {"format": {"duration": 8}}, [0], [frame]

    monkeypatch.setattr(videoreview, "frame_sheets", fake_sheets)
    revisions = [
        dict(change="在接点前后调整剪点", segment=None, start=1.9, end=2.1),
        dict(change="保留末段反应", segment="D", start=None, end=None),
    ] if revise else []
    decision = dict(action="revise" if revise else "adopt", reason="已核对剪点", revisions=revisions)
    replies.extend([("finecut_review", dict(action="pass", reason="动作成立")), ("finecut_decision", decision)])
    args = (tmp_path, "d", movie, tmp_path / "review", dict(cuts=[dict(segment=s) for s in "ABCD"]))
    for _ in range(2):
        if revise:
            with pytest.raises(FeedbackMismatch) as caught:
                videoreview.verify_movie(*args)
            assert caught.value.revisions == revisions
            spans = [(s, i * 2, i * 2 + 2) for i, s in enumerate("ABCD")]
            assert filmedit.resolve_structured_revisions(caught.value.revisions, "ABCD", spans) == ["A", "B", "D"]
        else:
            assert videoreview.verify_movie(*args)["decision"]["action"] == "adopt"
    assert [r.purpose for r in calls] == ["finecut_review", "finecut_decision"]


def test_existing_narrow_decision_survives_strict_transport_change(tmp_path, wire):
    calls, replies = wire
    schema = videoreview.finecut_decision_schema(["adopt", "revise"], ["A"])
    assert schema["required"] == ["action", "reason"]
    assert schema["properties"]["revisions"]["items"]["required"] == ["change"]
    original = canonical(schema)
    prior = dict(action="adopt", reason="旧版审核通过")
    receipt = dict(basis=sha256_bytes(canonical([{}, "旧输入", schema, []])), result=prior)
    path = tmp_path / "finecut_decision.json"
    path.write_bytes(canonical(receipt))
    args = (tmp_path, "d", "expert", "finecut_decision", tmp_path)
    assert videoreview.media_verdict(*args, "旧输入", schema)["result"] == prior
    assert not calls and path.read_bytes() == canonical(receipt)
    replies.append(("finecut_decision", dict(action="adopt", reason="新的成片已核对", revisions=[])))
    for _ in range(2):
        assert videoreview.media_verdict(*args, "新输入", schema)["result"]["reason"] == "新的成片已核对"
    assert len(calls) == 1 and canonical(schema) == original


def test_optional_fields_remain_optional_for_legacy_executor(tmp_path, monkeypatch):
    schema = videoreview.finecut_decision_schema(["revise", "adopt"], ["A"])
    before = canonical(schema)
    result = dict(action="revise", reason="只需修 A 段", revisions=[dict(segment="A", change="保留反应")])

    def start(req):
        assert canonical(req.schema) == before
        assert req.prompt == "核对局部修订"
        return ExecOutcome(True, structured=result)

    executor = SimpleNamespace(strict_schema=False, start=start)
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (executor, {}, {}, None))
    saved = videoreview.media_verdict(tmp_path, "d", "expert", "finecut_decision", tmp_path,
                                      "核对局部修订", schema)
    assert saved["result"] == result


def test_continuity_confirmation_keeps_its_two_field_contract(tmp_path, wire):
    calls, replies = wire
    result = dict(action="确认提交", reason="已保留承接点")
    replies.append(("prompt_confirmation", result))
    schema = videoreview.decision_schema(["确认提交", "退回补修"])
    assert videoreview.media_verdict(tmp_path, "d", "expert", "prompt_confirmation", tmp_path,
                                     "确认承接调整", schema)["result"] == result
    assert set(calls[0].schema["properties"]) == {"action", "reason"}


def test_director_feedback_review_dispatches_only_the_checked_cut(tmp_path, monkeypatch, wire):
    calls, replies = wire
    monkeypatch.setattr(bundledfinecut, "episode_expert", videosegment.episode_expert)
    monkeypatch.setattr(filmedit, "script_material", lambda _: ({}, []))
    monkeypatch.setattr(bundledfinecut, "feedback_sheet", lambda movie, window, path: path.write_bytes(b"frame"))
    (tmp_path / "timeline.json").write_bytes(canonical(dict(clips=[
        dict(out0=0, out1=4), dict(out0=4, out1=8), dict(out0=8, out1=12)])))
    before = tmp_path / "before.mp4"
    before.write_bytes(b"old")
    plan = dict(cuts=[dict(segment=s) for s in "ABC"],
                visualChecks=[dict(before=dict(start=5, end=6), after=dict(start=5, end=6))])
    replies.extend([
        ("finecut_feedback", dict(passed=True, finding="第 5 秒修改符合要求")),
        ("finecut_decision", dict(action="adopt", reason="该剪点通过", revisions=[])),
    ])
    result = bundledfinecut.verify_feedback(tmp_path, "d", tmp_path, before, tmp_path / "after.mp4",
                                            "调整中段剪点", plan)
    assert result["scope"] == ["B"]
    assert [req.purpose for req in calls] == ["finecut_feedback", "finecut_decision"]
    assert calls[1].schema["properties"]["revisions"]["items"]["properties"]["segment"]["enum"] == ["B", None]


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_strict_cli_serializes_rework_confirmation_without_live_call(tmp_path, monkeypatch, name):
    from workbench.executors import cli

    adapter = cli.CodexExecutor() if name == "codex" else cli.ClaudeExecutor()
    monkeypatch.setattr(adapter, "binary", lambda: Path("/test/offline"))
    monkeypatch.setattr(cli, "launch_env", lambda *_: {"CODEX_HOME": str(tmp_path / "empty")})
    monkeypatch.setattr(videosegment, "episode_expert", lambda *_: (adapter, {}, {}, None))
    prior_submission(tmp_path / "round-0", ORIGINAL)
    # The last two board windows share a single shot in the submitted prompt.
    frozen_board(tmp_path, monkeypatch, [dict(id=str(i), segment="A", order=i,
                                               continuation="same" if i == 3 else None) for i in (1, 2, 3)])
    sent = []

    def invoke(argv, cwd, prompt, *args, **kwargs):
        if name == "codex":
            serialized = Path(argv[argv.index("--output-schema") + 1]).read_text()
        else:
            serialized = argv[argv.index("--json-schema") + 1]
        schema = json.loads(serialized)
        assert not list(missing_fields(schema))
        sent.append(schema)
        result = (dict(edits=[dict(before=OLD,after=NEW)]) if len(sent) == 1 else
                  dict(action="确认提交", reason="已核对", repairShots=[], shotEdits=[]))
        validate(result, schema)
        if name == "codex":
            event = dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(result)))
            return 0, json.dumps(event) + '\n{"type":"turn.completed"}', ""
        return 0, json.dumps(dict(is_error=False, subtype="success", structured_output=result)), ""

    monkeypatch.setattr(cli, "invoke", invoke)
    for _ in range(2):
        revised = h3rework.confirmed_rework(tmp_path, "d", "A", tmp_path / "round-1",
                                            "[Shot 2] [Shot 3] 只改停车动作", [])
        assert revised == ORIGINAL.replace(OLD, NEW)
    assert len(sent) == 2
    assert set(sent[1]["required"]) == {"action", "reason", "repairShots", "shotEdits"}
    assert sent[1]["properties"]["action"]["type"] == "string"
    assert sent[1]["properties"]["repairShots"]["items"]["enum"] == [2]
