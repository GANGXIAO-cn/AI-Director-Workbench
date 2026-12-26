"""A finished local writer is different from a remote request still in flight."""
import pytest
from test_puggy_autonomy import latest, start
from test_puggy_round import execute, retry, ideas
from test_puggy_search import EVENT, report
from test_social_publisher import bound_env, supply, fixture
from workbench import spfeedback
from workbench.executors.base import ExecOutcome
from workbench.db import transaction


@pytest.mark.parametrize("partial", [False, True])
def test_manual_continue_after_local_timeout(tmp_path, monkeypatch, partial):
    env, pid = bound_env(tmp_path)
    wb = env.wb
    calls, feedback = supply(monkeypatch, env, pid)
    feedback.update(fixture(22))
    spfeedback.sync(wb, pid, lambda _: None)
    reason = "failed to refresh available models: request timed out\n\ntimeout"
    env.codex.script = [
        lambda req: ExecOutcome(True, text=report(), events=[EVENT]),
        *([lambda req: ideas("甲乙")] if partial else []),
        lambda req: ExecOutcome(False, error_class="timeout", diagnostic=reason),
        lambda req: ideas("丙丁戊" if partial else "甲乙丙丁戊"),
    ]
    first = start(env, pid, "公园", candidate_count=5, online=True, model="gpt-6.3-astra")
    assert latest(env, pid)["status"] == "failed"
    if not partial:
        # Earlier releases stored Codex stderr as the reason.
        with transaction(wb.db_path) as db:
            db.execute("UPDATE free_turn SET reason=? WHERE id=?", (reason, first["turnId"]))
    previous = latest(env, pid)
    second = retry(wb, pid, first)
    execute(wb, second)
    execute(wb, second)
    run = latest(env, pid)
    assert run["status"] == "succeeded", run["reason"]
    assert [c["title"] for c in run["candidates"]] == list("甲乙丙丁戊")
    assert len(calls) == 2 and run["feedback"]["version"] == 22
    assert run["search"]["counts"]["verified"] == 1
    search, *writers = env.codex.calls
    assert search.purpose == "topic_search" and search.timeout == 600
    assert all(req.purpose == "topic_research" and req.timeout == 1800 for req in writers)
    assert [req.schema["properties"]["candidates"]["minItems"] for req in writers] == ([5,3,3] if partial else [5,5])
    assert "超时" in previous["reason"] and "timeout" not in previous["reason"]
