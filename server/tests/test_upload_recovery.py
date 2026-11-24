"""Upload failures resume the same round without resubmitting cloud tasks."""
import json
import time

import httpx
import pytest

from workbench import production_steps, videosegment
from workbench.cloudtask import PollInterrupted
from workbench.h3online import RunningHub
from workbench.videoqueue import VideoQueue, interrupted_upload
from test_videoqueue import setup, account, body


@pytest.fixture
def uploads(monkeypatch):
    seg = dict(params=dict(seed=None, instanceType="plus"), prompt="unchanged")
    assets = {k: dict(name=k + ".png", path=k, kind="image") for k in ("one", "two")}
    prepared = (seg, assets, {k: k.encode() for k in assets})
    calls = dict(uploads=[], submits=[], queries=[])
    monkeypatch.setattr(videosegment, "prepare", lambda *a, **kw: (prepared, []))
    monkeypatch.setattr(RunningHub, "graph", lambda *a: {})
    monkeypatch.setattr(videosegment, "overrides", lambda *a, **kw: [])

    def upload(hub, name, raw):
        calls["uploads"].append(name)
        return "remote/" + name

    def submit(hub, workflow, nodes, instance):
        calls["submits"].append(workflow)
        return dict(code=0, data=dict(taskId="accepted-original"))

    def poll(hub, task, *a, **kw):
        calls["queries"].append(task)
        raise PollInterrupted()

    monkeypatch.setattr(RunningHub, "upload", upload)
    monkeypatch.setattr(RunningHub, "submit", submit)
    monkeypatch.setattr(videosegment, "fetch_output", poll)
    return calls, upload


def run_dispatch(q):
    q.dispatch()
    for worker in q.running.values():
        worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize("failed_file,error", [
    ("one.png", httpx.WriteTimeout("The write operation timed out")),
    ("two.png", httpx.ReadTimeout("The read operation timed out")),
    ("two.png", httpx.ConnectError("disconnected")),
    ("two.png", httpx.HTTPStatusError("busy", request=httpx.Request("POST", "https://example.test"),
                                     response=httpx.Response(503))),
])
def test_upload_resumes_after_backoff_restart_and_pause_without_duplicate_submission(
    setup, uploads, monkeypatch, failed_file, error
):
    q = setup
    calls, success = uploads
    account(q, "only", 1)
    q.enqueue_batch("d", [body("A"), body("B")])
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用' WHERE segment='B'")
    attempts = []

    def fail_once(hub, name, raw):
        attempts.append(name)
        if name == failed_file and attempts.count(name) == 1:
            raise error
        return success(hub, name, raw)

    monkeypatch.setattr(RunningHub, "upload", fail_once)
    run_dispatch(q)
    folder = q.directory("d", "A", 0)
    before = json.loads((folder / "trial.json").read_text())
    assert before["status"] == "uploading" and not before.get("task")
    assert before["files"] == ({} if failed_file == "one.png" else {"one": "remote/one.png"})
    with q.db() as db:
        row = db.execute("SELECT * FROM job WHERE segment='A'").fetchone()
        assert (row["state"], row["round"], row["changes"]) == ("排队中", 0, "[]")
        assert "等待自动重试" in row["error"]
        assert db.execute("SELECT until FROM media_retry").fetchone()[0] > time.time()
    run_dispatch(q)
    assert attempts.count(failed_file) == 1

    # Durable upload receipts survive a new queue instance; pause still wins.
    q = VideoQueue(q.data)
    q.pause("d", True)
    with q.db() as db:
        db.execute("UPDATE media_retry SET until=0")
    run_dispatch(q)
    assert attempts.count(failed_file) == 1
    q.pause("d", False)
    run_dispatch(q)
    after = json.loads((folder / "trial.json").read_text())
    assert after["seed"] == before["seed"]
    assert after["binding"] == before["binding"]
    assert after["files"] == {"one": "remote/one.png", "two": "remote/two.png"}
    assert after["task"] == "accepted-original"
    assert calls["uploads"] == ["one.png", "two.png"]
    assert attempts.count(failed_file) == 2
    run_dispatch(q)  # Resume querying a confirmed task; do not upload or submit again.
    assert len(calls["submits"]) == 1
    assert calls["queries"] == ["accepted-original"] * 2
    with q.db() as db:
        assert db.execute("SELECT state FROM job WHERE segment='B'").fetchone()[0] == "已采用"
        assert db.execute("SELECT count(*) FROM video_round WHERE segment='A'").fetchone()[0] == 1


def test_submit_timeout_is_not_an_upload_retry(setup, uploads, monkeypatch):
    q = setup
    calls, _ = uploads
    account(q, "only", 1)
    q.enqueue_batch("d", [body("A")])

    def unknown(*a):
        calls["submits"].append("unknown")
        raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(RunningHub, "submit", unknown)
    run_dispatch(q)
    run_dispatch(q)
    with q.db() as db:
        assert db.execute("SELECT state FROM job").fetchone()[0] == "待核对"
        assert db.execute("SELECT count(*) FROM media_retry").fetchone()[0] == 0
    assert calls["submits"] == ["unknown"]
    with pytest.raises(ValueError, match="可能已接单"):
        q.retry("d", "A")


def test_authentication_failure_does_not_loop(setup, uploads, monkeypatch):
    q = setup
    account(q, "only", 1)
    q.enqueue_batch("d", [body("A")])

    def unauthorized(*a):
        raise httpx.HTTPStatusError("unauthorized", request=httpx.Request("POST", "https://example.test"),
                                    response=httpx.Response(401))

    monkeypatch.setattr(RunningHub, "upload", unauthorized)
    run_dispatch(q)
    with q.db() as db:
        assert db.execute("SELECT state FROM job").fetchone()[0] == "需处理"
        assert db.execute("SELECT count(*) FROM media_retry").fetchone()[0] == 0


@pytest.mark.parametrize("receipt,step,error,expected", [
    (None, "工作台正在上传参考素材", "The write operation timed out", True),
    ({"files": {"one": "saved"}}, "工作台正在上传参考素材", "The read operation timed out", True),
    ({"status": "submitting"}, "工作台正在上传参考素材", "The read operation timed out", False),
    ({"task": "original"}, "工作台正在上传参考素材", "The read operation timed out", False),
    ({"nodeInfoList": [{"x": 1}]}, "工作台正在上传参考素材", "The read operation timed out", False),
    (None, "正在向 H3 提交，本轮接单待确认", "The read operation timed out", False),
    (None, "工作台正在上传参考素材", "invalid image", False),
])
def test_only_proven_legacy_upload_timeouts_are_recoverable(tmp_path, receipt, step, error, expected):
    production_steps.save_step(tmp_path, step)
    if receipt is not None:
        (tmp_path / "trial.json").write_text(json.dumps(receipt))
    assert interrupted_upload(tmp_path, error) is expected


def test_legacy_recovery_respects_pause_end_and_completed_work(setup):
    q = setup
    q.enqueue_batch("d", [body(s) for s in "ABC"])
    for seg in "ABC":
        folder = q.directory("d", seg, 0)
        production_steps.save_step(folder, "工作台正在上传参考素材")
    with q.db() as db:
        db.execute("UPDATE job SET state='需处理',error='The read operation timed out'")
        db.execute("UPDATE job SET state='已采用' WHERE segment='C'")
    (q.directory("d", "B", 0) / "trial.json").write_text(json.dumps(dict(task="already-accepted")))
    q.pause("d", True)
    q.dispatch()
    with q.db() as db:
        assert db.execute("SELECT state FROM job WHERE segment='A'").fetchone()[0] == "需处理"
        db.execute("UPDATE episode_control SET paused=0,ended=1")
    q.dispatch()
    with q.db() as db:
        assert db.execute("SELECT state FROM job WHERE segment='A'").fetchone()[0] == "需处理"
        db.execute("UPDATE episode_control SET ended=0")
    q.dispatch()  # No configured account: inspect migration without launching work.
    with q.db() as db:
        assert [r[0] for r in db.execute("SELECT state FROM job ORDER BY segment")] == ["排队中", "需处理", "已采用"]
