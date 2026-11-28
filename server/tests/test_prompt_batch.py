from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import pytest

from helpers import Env
from workbench.app import Worker
from workbench.errors import Rejected
from workbench.executors.fake import review, quota_exhausted


def setup_episode(env):
    pid, eid = env.new_episode()
    env.adopt_story(eid)
    env.script(eid)
    plan = env.plan86({sid:[8000] for sid in ("G01","G02","G03")})
    env.save_adopt(eid,"plan",plan)
    content = env.prompts_for(plan,env.image(pid,eid)["versionId"])
    version, _ = env.save_adopt(eid,"prompts",content)
    return eid, version, content


def segment_jobs(wb, version):
    return {sid: wb.start_prompt_review(version, sid, "cold_read", "read-"+sid)["runId"]
            for sid in ("G01", "G02", "G03")}


def test_segment_transaction_replay_and_worker_limit(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    eid, version, _ = setup_episode(env)
    with pytest.raises(Rejected, match="已取消整版"):
        wb.start_prompt_review_batch(version, "cold_read", "batch")
    with ThreadPoolExecutor(max_workers=2) as callers:
        first, replay = [future.result() for future in
                         [callers.submit(segment_jobs, wb, version) for _ in range(2)]]
    assert first == replay
    assert set(wb.pending_runs()) == set(first.values())
    ready, release = Barrier(3), Event()
    def delayed(req):
        ready.wait(timeout=15)
        assert release.wait(timeout=15)
        return review(req)
    env.role_executor(eid, "review", "prompts").script = [delayed,delayed]
    worker = Worker(wb)
    try:
        for rid in first.values():
            worker.submit(rid)
        ready.wait(timeout=15)
        active = wb.prompt_review_status(version)
        assert sorted(r["coldRead"]["activeRun"]["state"] for r in active.values()) == ["queued","running","running"]
        with pytest.raises(Rejected,match="已在"):
            wb.start_prompt_review(version,"G03","cold_read","other-entry")
        with pytest.raises(Rejected,match="先完成本段冷读"):
            wb.start_prompt_review(version,"G03","comparison","early")
    finally:
        release.set()
        worker.pool.shutdown(wait=True)
    assert all(v["coldRead"]["state"] == "passed" for v in wb.prompt_review_status(version).values())
    for sid in first:
        env.drain(wb.start_prompt_review(version,sid,"comparison","compare-"+sid)["runId"])
    assert all(v["ok"] for v in wb.prompt_review_status(version).values())


def test_partial_failure_and_invalid_segment(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    eid, version, content = setup_episode(env)
    cold = segment_jobs(wb, version)
    env.role_executor(eid, "review", "prompts").script = [quota_exhausted]
    for rid in cold.values():
        env.drain(rid)
    with pytest.raises(Rejected,match="先完成本段冷读"):
        wb.start_prompt_review(version, "G01", "comparison", "before-retry")
    env.drain(wb.retry_run(cold["G01"])["runId"])
    assert all(item["coldRead"]["state"] == "passed" for item in wb.prompt_review_status(version).values())
    del content["segments"]["G02"]
    art = env.art(eid,"prompts")
    partial = wb.save_manual(art["id"],version,content,"partial")["versionId"]
    with pytest.raises(Rejected,match="G02"):
        wb.start_prompt_review(partial,"G02","cold_read","invalid")
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM run WHERE target_version_id=?",(partial,)).fetchone()[0] == 0


def test_stopped_segment_drops_late_result_and_keeps_siblings_queued(tmp_path):
    env = Env(tmp_path)
    eid, version, _ = setup_episode(env)
    wb = env.wb
    jobs = segment_jobs(wb, version)
    started, release = Event(), Event()
    def delayed(req):
        started.set()
        assert release.wait(15)
        return review(req)
    env.role_executor(eid, "review", "prompts").script = [delayed]
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(env.drain,jobs["G01"])
        try:
            assert started.wait(15)
            wb.stop_run(jobs["G01"])
            with env.db() as db:
                assert db.execute("SELECT t.state FROM task t JOIN run r ON t.id=r.task_id WHERE r.id=?",
                                  (jobs["G01"],)).fetchone()[0] == "queued"
        finally:
            release.set()
        future.result()
    state = wb.prompt_review_status(version)
    assert state["G01"]["coldRead"] == {"state":"needed"}
    assert state["G02"]["coldRead"]["activeRun"]["runId"] == jobs["G02"]
    assert wb.retry_run(jobs["G01"])["runId"] != jobs["G01"]
