"""Report starts, saved answers and explicit recovery belong to the original task."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_stress_report_routing import prepare
from workbench.errors import ReportLimitReached
from workbench.executors.fake import draft, sections
from workbench.service import Workbench


def dispatch(wb, eid, cid, n):
    return wb.create_task(eid, "stress", "对照当前剧本交故事审查报告", creation_role="review",
                          automatic_run=cid, continuous_report=cid, command_id=f"{cid}:create:report-{n}")


def reports(tmp_path, successful):
    env, eid, cid = prepare(tmp_path)
    wb = env.wb
    wb._continuous_cursor(cid, stage="stress", phase="draft", stressRouting=1)
    for n in range(3):
        job = dispatch(wb, eid, cid, n)
        if n in successful:
            env.role_executor(eid, "review", "stress").script = [
                lambda req, index=n: draft(req, scope="05", retelling="检查门锁", diagnosis=f"第 {index+1} 份，检查了门锁。",
                                           issues="[]", options="[]", productionNotes="[]")]
            env.drain(job["runId"])
        else:
            wb._finish(job["runId"], "failed", reason="报告结构不完整", attempts=1)
        # The failed or completed run has already left the execution queue.
        wb._continuous_cursor(cid, queue=[])
    assert wb._continuous_record(cid)["cursor"]["stressReports"] == 3
    assert len(env.art(eid, "stress")["versions"]) == len(successful)
    for executor in wb.executors.values():
        executor.calls.clear()
    return env, eid, cid, job


def test_three_starts_two_valid_no_fourth_whole_report_or_new_manifest(tmp_path):
    env, eid, cid, last = reports(tmp_path, {0, 2})
    wb = env.wb
    assert dispatch(wb, eid, cid, 2) == last
    before = wb._continuous_record(cid)["cursor"]
    run_dirs = set(wb.store.run_dir(last["runId"]).parent.iterdir())
    with pytest.raises(ReportLimitReached):
        dispatch(wb, eid, cid, 3)
    assert wb._continuous_record(cid)["cursor"] == before
    assert set(wb.store.run_dir(last["runId"]).parent.iterdir()) == run_dirs
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM task WHERE episode_id=? AND stage='stress'", (eid,)).fetchone()[0] == 3
    assert not any(e.calls for e in wb.executors.values())


@pytest.mark.parametrize("successful", [{0, 2}, {0, 1, 2}, set()])
def test_resume_counts_starts_separately_from_effective_versions(tmp_path, successful):
    env, eid, cid, _ = reports(tmp_path, successful)
    wb = env.wb = Workbench(env.wb.store.root, env.wb.executors)
    result = wb._advance_continuous(cid)
    calls = [r for e in wb.executors.values() for r in e.calls]
    assert result["cursor"]["stressReports"] == 3
    art = env.art(eid, "stress")
    assert len(art["versions"]) == len(successful)
    judgments = [json.loads(sections(r.prompt)["judgment_materials"]) for r in calls
                 if wb.run_manifest(r.run_id)["manifest"].get("judgmentKind") == "采用决定"]
    if not successful:
        assert result["state"] == "failed" and "上限" in result["reason"]
        assert not calls and not art["adopted_version_id"]
        return
    assert result["state"] == "done", result["reason"]
    assert art["adopted_version_id"] == art["versions"][-1]["id"]
    if len(successful) == 3:
        assert not judgments
    else:
        assert len(judgments) == 1 and judgments[0]["reportLimitReached"] is True
    assert not env.images.sent


def test_concurrent_report_commands_reuse_the_same_pending_request(tmp_path):
    env, eid, cid = prepare(tmp_path)
    wb = env.wb
    wb._continuous_cursor(cid, stage="stress", phase="draft", stressRouting=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = list(pool.map(lambda n: dispatch(wb, eid, cid, n), [0, 1]))
    cursor = wb._continuous_record(cid)["cursor"]
    assert jobs[0] == jobs[1]
    assert cursor["queue"] == cursor["ownedRuns"] == [jobs[0]["runId"]]
    assert cursor["stressReports"] == 1
    assert not env.images.sent


def test_report_returned_before_second_claim_is_taken_once_even_after_pause(tmp_path):
    from workbench.errors import Conflict

    env, eid, cid = prepare(tmp_path)
    wb = env.wb
    wb._continuous_cursor(cid, stage="stress", phase="draft", stressRouting=1)
    job = dispatch(wb, eid, cid, 0)
    env.drain(job["runId"])
    received, = env.art(eid, "stress")["versions"]
    before = [len(e.calls) for e in wb.executors.values()]
    assert dispatch(wb, eid, cid, 1) == job
    wb.pause_continuous(cid)
    with pytest.raises(Conflict):
        dispatch(wb, eid, cid, 2)
    assert [len(e.calls) for e in wb.executors.values()] == before
    assert wb._continuous_record(cid)["cursor"]["stressReports"] == 1
    restarted = env.wb = Workbench(wb.store.root, wb.executors)
    assert restarted.restart_continuous_runs() == []
    result = restarted.resume_continuous(cid, "director-resume")
    assert result["state"] == "done" and result["cursor"]["stressReports"] == 1
    assert env.art(eid, "stress")["adopted_version_id"] == received["id"]
    assert sum(r.purpose == "stress_cold_read" for ex in wb.executors.values() for r in ex.calls) == 1
    assert not env.images.sent
