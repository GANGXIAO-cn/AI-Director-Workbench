"""Check model-facing requests, without tightening the reader for historic replies."""
import pytest

from helpers import Env
from workbench import contracts, publishing, workflow


def assert_closed_objects(schema, path="$"):
    if schema.get("type") == "object" or "properties" in schema:
        props = schema["properties"]
        assert schema.get("additionalProperties") is False, path
        assert set(schema["required"]) == set(props), path
        assert len(schema["required"]) == len(props), path
        for name, child in props.items():
            assert_closed_objects(child, f"{path}.{name}")
    if "items" in schema:
        assert_closed_objects(schema["items"], path + "[]")
    for index, branch in enumerate(schema.get("anyOf", ())):
        assert_closed_objects(branch, f"{path}.anyOf[{index}]")


def test_01_to_06_real_dispatch_including_cold_read(tmp_path):
    env = Env(tmp_path)
    _, eid = env.new_episode()
    result = env.wb.start_continuous(eid, target_stage="stress", command_id="contracts")
    assert result["state"] == "done", result["reason"]
    calls = [req for adapter in (env.codex, env.ag) for req in adapter.calls]
    with env.db() as db:
        stages = dict(db.execute("SELECT r.id,t.stage FROM run r JOIN task t ON r.task_id=t.id"))
    assert {stages.get(req.run_id) for req in calls} >= set(workflow.ORDER[:6])
    assert any(req.purpose == "review" for req in calls)
    cold, = [req for req in calls if req.purpose == "stress_cold_read"]
    assert cold.schema is None and cold.reply_format == "text-v2"
    for req in calls:
        if req is cold:
            continue
        if req.reply_format=="fields-v2":
            assert req.schema is None and "直接提交所需的业务" in req.prompt
            assert "本次只做指定判断" not in req.prompt and "reply 是业务" not in req.prompt
            continue
        assert req.schema and req.schema.get("type") == "object", req.purpose
        assert_closed_objects(req.schema, req.purpose)


def test_07_to_09_local_edit_expert_and_segment_writing_contracts(tmp_path):
    wb = Env(tmp_path).wb
    for stage, field in (("asset_design", "assets"), ("plan", "segments"), ("prompts", "segments")):
        run = dict(purpose="revise", provider="codex", base_version_id="current")
        local = dict(localEdit=dict(field=field, id="item"))
        expert = dict(contextProfile="bounded_judgment",
                      stageDialogue=dict(request="核对指定项", internalJudgment="返修独审复看"))
        for manifest in (local, expert):
            _, schema, document, *_ = wb._reply_contract(
                run, dict(stage=stage), manifest, [], None, False, None, None)
            assert not document
            assert "changes" in schema["properties"]
            if manifest is expert:
                assert "reply" in schema["properties"]
                assert "directorRequest" not in schema["properties"]
            assert_closed_objects(schema, stage)
    # Per-segment writers call the same builder directly, outside _reply_contract.
    assert_closed_objects(contracts.writing_schema())


@pytest.mark.parametrize("review_pass", ["story", "script", "plan", "prompts", "cold_read", "comparison"])
def test_new_reviews_are_strict_but_old_issues_can_omit_decision_id(review_pass):
    schema = contracts.review_content_schema(review_pass)
    assert_closed_objects(schema, review_pass)
    assert "decisionId" in schema["properties"]["issues"]["items"]["required"]
    old = contracts.branch_schema("review", strict_review=False)
    assert "decisionId" not in old["properties"]["issues"]["items"]["required"]


@pytest.mark.parametrize("settings", [{}, {"copy_format": "instrumental_v1"}])
def test_10_publish_draft_includes_nested_platforms_and_cues(settings):
    schema = publishing.unified_draft_schema(settings)
    assert set(schema["properties"]["platforms"]["properties"]) == {
        "youtube", "facebook", "instagram", "tiktok"}
    assert "cues" in schema["properties"]
    assert_closed_objects(schema, "publish")
