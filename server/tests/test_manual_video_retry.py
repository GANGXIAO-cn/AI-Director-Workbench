"""Director actions use isolated queue data and simulated model/platform responses."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_continuity_targets import FRAMES, SOURCE, actions, writer
from test_fal_prompt_recovery import Invalid, enqueue, network, prepared, queue, run_job
from test_videochannels import clip
from test_videoqueue import account, body, setup
from workbench import cloudtask, h3online, h3rework, remake_compare, remakeapi, videoapi, videosegment
from workbench.errors import Rejected
from workbench.remake import RemakeStore
from workbench.storage import canonical
from workbench.videoqueue import VideoQueue


def client(q):
    app = FastAPI()
    app.include_router(videoapi.router(q, False))
    return TestClient(app)


def dispatch(q):
    q.dispatch()
    for worker in list(q.running.values()):
        worker.join(5)
        assert not worker.is_alive()


def row(q, segment):
    with q.db() as db:
        return dict(db.execute("SELECT * FROM job WHERE delivery='d' AND segment=?", (segment,)).fetchone())


def test_automatic_recheck_then_manual_correction_through_adoption(setup, monkeypatch):
    q = setup
    account(q, "original", 1)
    q.enqueue_batch("d", [body("A"), body("B")])
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用' WHERE segment='B'")
    untouched = row(q, "B")
    invalid = actions()
    invalid[0]["after"] = "Lost text."
    calls = writer(monkeypatch, [invalid, invalid, actions()], dict(model="same"))
    events = []

    def prepare(data, delivery, segment, deps, sources, out, changes):
        assert segment == "A"
        h3rework.compile_revision(data, delivery, SOURCE, [], FRAMES, out.parent)
        return (), []

    def generate(data, delivery, segment, out, account, **kwargs):
        events.append(("generate", segment, account["name"]))
        (out / "trial.json").write_bytes(canonical(dict(status="downloaded", task="video")))

    def review(data, delivery, segment, *args):
        events.append(("review", segment))
        return dict(visualReview=dict(decision="采用"))

    monkeypatch.setattr(videosegment, "prepare", prepare)
    monkeypatch.setattr(videosegment, "generate", generate)
    monkeypatch.setattr(videosegment, "review", review)
    dispatch(q)
    assert "等待自动重试" in row(q, "A")["error"]
    assert len(calls) == 2 and not events
    with q.db() as db:
        db.execute("UPDATE media_retry SET until=0 WHERE segment='A'")
    dispatch(q)
    dispatch(q)
    assert row(q, "A")["state"] == "需处理" and len(calls) == 2 and not events
    q.pause("d", True)
    assert client(q).post("/api/video/d/A/retry").json()["jobs"][0]["state"] == "排队中"
    with pytest.raises(ValueError):
        q.retry("d", "A")
    restarted = VideoQueue(q.data)
    dispatch(restarted)
    assert len(calls) == 2 and not events
    restarted.pause("d", False)
    dispatch(restarted)
    dispatch(restarted)
    assert [r.attempt for r in calls] == [1, 2, 3]
    assert events == [("generate", "A", "original"), ("review", "A")]
    assert row(restarted, "A")["state"] == "已采用" and row(restarted, "A")["round"] == 0
    assert row(restarted, "B") == untouched and restarted.view("d")["budget"]["reworkUsed"] == 0


def test_capacity_wait_does_not_rewrite_rows_and_dispatches_when_free(setup, monkeypatch):
    q = setup
    account(q, "original", 1)
    q.enqueue_batch("d", [body("A"), body("B")])
    with q.db() as db:
        db.execute("UPDATE job SET state='待核对',account='original' WHERE segment='A'")
    before = row(q, "B")
    launches = []
    monkeypatch.setattr(q, "execute", lambda job, acct, *_: launches.append((job["segment"], acct["name"])))
    dispatch(q)
    assert not launches and "并发已满" in q.view("d")["jobs"][1]["action"]
    assert row(q, "B") == before
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用' WHERE segment='A'")
    dispatch(q)
    assert launches == [("B", "original")]


def test_failed_manual_correction_rechecks_without_growing_automatic_wait(setup, monkeypatch):
    q = setup
    account(q, "original", 1)
    q.enqueue("d", "A", [])
    invalid = actions()
    invalid[0]["after"] = "Lost text."
    calls = writer(monkeypatch, [invalid] * 4, dict(model="same"))

    def prepare(data, delivery, segment, deps, sources, out, changes):
        h3rework.compile_revision(data, delivery, SOURCE, [], FRAMES, out.parent)
        pytest.fail("invalid prompt reached submission")

    monkeypatch.setattr(videosegment, "prepare", prepare)
    dispatch(q)
    with q.db() as db:
        wait = db.execute("SELECT until,attempts FROM media_retry").fetchone()
        assert wait["until"] > 0 and wait["attempts"] == 1
        db.execute("UPDATE media_retry SET until=0")
    dispatch(q)
    for n in (3, 4):
        item = q.view("d")["jobs"][0]
        assert item["state"] == "需处理" and item["canRetryPreparation"]
        q.retry("d", "A", expected=item["retryToken"])
        dispatch(q)
        assert len(calls) == n and "等待自动重试" in row(q, "A")["error"]
        dispatch(q)
        assert len(calls) == n and row(q, "A")["state"] == "需处理"
        with q.db() as db:
            assert tuple(db.execute("SELECT until,attempts FROM media_retry").fetchone()) == (0, 1)
    assert not list(q.root.rglob("trial.json"))


def test_runninghub_real_rework_receipts_after_four_declines(setup, monkeypatch):
    q = setup
    account(q, "original", 1)
    q.enqueue_batch("d", [body("A")])
    sample = clip(q.data / "sample.mp4")
    source = prepared(1, duration=5)
    source[0]["params"]["seed"] = 7
    uploads, submits, reviews = [], [], []

    class Hub:
        def __init__(self, client, site, key):
            assert key == "sample-original"

        def graph(self, workflow):
            return {}

        def upload(self, name, data):
            uploads.append(name)
            return "handle"

        def submit(self, workflow, nodes, instance):
            submits.append(workflow)
            if 2 <= len(submits) <= 5:
                return dict(code=821, msg="declined")
            return dict(code=0, data=dict(taskId=str(len(submits))))

    def fetch(hub, task, pending, *args, **kwargs):
        pending.write_bytes(sample)
        return dict(code=0)

    def review(data, delivery, segment, out, *args):
        reviews.append(out.name)
        if len(reviews) == 1:
            return dict(visualReview=dict(decision="局部返工", localChange="只调整第 1 镜"))
        return dict(visualReview=dict(decision="采用"))

    monkeypatch.setattr(videosegment, "RunningHub", Hub)
    monkeypatch.setattr(videosegment, "fetch_output", fetch)
    monkeypatch.setattr(videosegment, "prepare", lambda *_: (source, []))
    monkeypatch.setattr(videosegment, "overrides", lambda *a, **kw: [])
    monkeypatch.setattr(videosegment, "review", review)
    dispatch(q)
    initial = q.directory("d", "A", 0) / "trial.json"
    original = initial.read_bytes()
    previous = None
    for i in range(4):
        dispatch(q)
        assert len(submits) == i + 2
        view = q.view("d")
        assert view["jobs"][0]["canResubmitVideo"] and "付费积分" in view["jobs"][0]["error"]
        assert view["budget"]["used"] == 1 and view["budget"]["reworkUsed"] == 0
        url = "/api/video/d/A/retry"
        token = view["jobs"][0]["retryToken"]
        if previous:
            assert previous != token
            replay = client(q).post(url, params=dict(resubmit=True, expected=previous))
            assert replay.json()["jobs"][0]["state"] == "需处理"
            dispatch(q)
            assert len(submits) == i + 2
        previous = token
        assert client(q).post(url, params=dict(resubmit=True, expected=token)).status_code == 200
    dispatch(q)
    dispatch(q)
    view = q.view("d")
    assert view["jobs"][0]["state"] == "已采用" and view["jobs"][0]["round"] == 1
    assert view["budget"]["used"] == 2 and view["budget"]["reworkUsed"] == 1
    assert reviews == ["round-0", "round-1"] and original == initial.read_bytes()
    assert len(submits) == 6 and len(set(submits)) == 1 and len(uploads) == 2
    assert len(list(q.directory("d", "A", 1).glob("failed-submission*.json"))) == 4


@pytest.mark.parametrize("status,code", [("cloud_failed", 805), ("rejected", 821)])
def test_same_account_after_four_failures(setup, monkeypatch, status, code):
    q = setup
    account(q, "original", 3)
    q.enqueue_batch("d", [body("A"), body("B")])
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用' WHERE segment='B'")
    calls = []
    def simulate(data, delivery, segment, folder, acct, **kwargs):
        calls.append((segment, acct["name"]))
        folder.mkdir(exist_ok=True, parents=True)
        if len(calls) == 5:
            (folder/"trial.json").write_bytes(canonical(dict(status="submitted", task="live")))
            raise ValueError("query interrupted")
        (folder/"trial.json").write_bytes(canonical(dict(status=status, code=code, binding={},
            task=str(len(calls)) if code == 805 else None)))
        raise ValueError("provider rejected")
    monkeypatch.setattr(videosegment, "prepare", lambda *_: ((), []))
    monkeypatch.setattr(videosegment, "generate", simulate)
    dispatch(q)
    if code == 805:
        dispatch(q)
    while len(calls) < 5:
        previous = len(calls)
        q.pause("d", True)
        item = q.view("d")["jobs"][0]
        assert item["state"] == "需处理" and item.get("canResubmitVideo")
        if code == 821:
            assert "付费积分" in item["error"] and "original" in item["error"]
        assert client(q).post("/api/video/d/A/retry").json()["jobs"][0]["state"] == "排队中"
        with pytest.raises(ValueError):
            q.retry("d", "A")
        dispatch(q)
        assert len(calls) == previous
        q.pause("d", False)
        dispatch(q)
        assert len(calls) == previous + 1
    assert calls == [("A", "original")] * 5
    view = q.view("d")
    assert view["jobs"][0]["round"] == 0 and view["jobs"][1]["state"] == "已采用"
    assert view["budget"]["used"] == 0 and not view["jobs"][0].get("canResubmitVideo")


def test_manual_correction_is_one_shot_including_restart(setup, monkeypatch):
    q = setup
    q.enqueue_batch("d", [body("A")])
    folder = q.directory("d", "A", 0).parent
    args = (q.data, "d", SOURCE, [], FRAMES, folder)
    def invalid():
        edits = actions()
        edits[0]["before"] = "not in the manuscript"
        return edits
    calls = writer(monkeypatch, [invalid(), invalid(), invalid(), actions()], dict(model="same"))
    for expected in (2, 3):
        with pytest.raises(h3rework.WriterRevisionError) as error:
            h3rework.compile_revision(*args)
        assert len(calls) == expected
        with q.db() as db:
            db.execute("UPDATE job SET state='需处理',error=?", (str(error.value),))
        with pytest.raises(ValueError):
            h3rework.compile_revision(*args)
        assert len(calls) == expected
        assert q.view("d")["jobs"][0].get("canRetryPreparation")
        q.retry("d", "A")
        with pytest.raises(ValueError):
            q.retry("d", "A")
        q = VideoQueue(q.data)
    assert h3rework.compile_revision(*args) == h3rework.compile_revision(*args)
    assert len(calls) == 4 and not list(folder.rglob("trial.json"))


def test_director_can_explicitly_resubmit_after_fal_rejection(queue, monkeypatch):
    enqueue(queue, monkeypatch)
    net = Invalid("submit")
    network(monkeypatch, net)
    source = prepared(1)
    run_job(queue, source, monkeypatch)
    dispatch(queue)
    assert len(net.body) == 1
    for n in range(2, 6):
        result = client(queue).post("/api/video/d/A/retry?resubmit=true")
        assert result.status_code == 200
        run_job(queue, source, monkeypatch)
        assert len(net.body) == n and queue.view("d")["jobs"][0].get("canResubmitVideo")


def test_remake_terminal_failure_and_interrupted_query(tmp_path, monkeypatch):
    store = RemakeStore(tmp_path)
    sid = "rmk_retry"
    store._dir(sid).mkdir()
    store.save(dict(id=sid, step=4, segments=[dict(id="S01", duration=5)],
                    assets=[], videos={"S01":dict(version=1, taskId="old", status="error",
                                                account="original", retryCount=4)}))
    folder = remake_compare.run_dir(store, sid, "S01", 1)
    folder.mkdir(parents=True)
    (folder/"input.json").write_text("{}")
    receipt = folder/"trial.json"
    old = dict(taskId="old", account="original", files={}, seed=7)
    receipt.write_bytes(canonical(old))
    assert not store.load(sid)["videos"]["S01"].get("canResubmitVideo")
    receipt.write_bytes(canonical(dict(old, cloudFailed=True)))
    assert store.load(sid)["videos"]["S01"].get("canResubmitVideo")
    monkeypatch.setattr(store, "_resolve_runninghub_account",
                        lambda _: (dict(name="original", key="fake", site="test"), "wf"))
    launches = []
    monkeypatch.setattr("threading.Thread", lambda **opts: SimpleNamespace(start=lambda: launches.append(opts["args"])))
    item = store.retry_segment_video(sid, "S01")["videos"]["S01"]
    assert item["version"] == 1 and not item["taskId"] and item["account"] == "original"
    store.retry_segment_video(sid, "S01")
    assert not json.loads(receipt.read_bytes()).get("taskId")
    assert len(launches) == 1 and list(folder.glob("failed-submission-*.json"))
    # A process restart during upload leaves an unaccepted request, still resumable.
    restarted = RemakeStore(tmp_path)
    monkeypatch.setattr(restarted, "_resolve_runninghub_account", store._resolve_runninghub_account)
    assert restarted.recover_inflight_media() == []
    restarted.retry_segment_video(sid, "S01")
    assert len(launches) == 2


@pytest.mark.parametrize("code", [805, 807])
def test_remake_query_then_same_version_and_account_after_terminal_failure(setup, monkeypatch, code):
    q = setup
    account(q, "original", 1)
    store = RemakeStore(q.data)
    sid, segment = "rmk_real_worker", "S01"
    folder = remake_compare.run_dir(store, sid, segment, 1)
    folder.mkdir(parents=True)
    seg = dict(id=segment, duration=5)
    store.save(dict(id=sid, step=4, segments=[seg], models=dict(videoChannel="original"),
                    assets=[dict(id="cat")], videos={segment:dict(version=1, status="error",
                    taskId="old", account="original", retryCount=4)}))
    snapshot = dict(segment=seg, prompt=dict(promptText="test", bindings=[dict(assetId="cat")]))
    (folder / "input.json").write_bytes(canonical(snapshot))
    receipt = folder / "trial.json"
    receipt.write_bytes(canonical(dict(taskId="old", account="original", files={"cat_1":"handle"},
                                       seed=7, submittedAt=10, workflowId="frozen")))
    payload = clip(q.data / "sample.mp4")
    submissions, queries, uploads = [], [], []

    class Hub:
        def __init__(self, client, site, key):
            assert key == "sample-original"

        def graph(self, workflow):
            return {}

        def upload(self, name, raw):
            uploads.append(name)
            return "new"

        def submit(self, workflow, nodes, instance):
            submissions.append(workflow)
            if len(submissions) <= 4:
                return dict(code=821)
            return dict(code=0, data=dict(taskId="success"))

    def fetch(hub, task, pending, *args, **kwargs):
        queries.append(task)
        if task == "old":
            assert kwargs["submitted_at"] == 10
            return dict(code=code)
        pending.write_bytes(payload)
        return dict(code=0)

    monkeypatch.setattr(store, "_resolve_asset_image_bytes", lambda *_: (b"cat", "cat.png", "abc"))
    monkeypatch.setattr(h3online, "RunningHub", Hub)
    monkeypatch.setattr(h3online, "overrides", lambda *a, **kw: [])
    monkeypatch.setattr(cloudtask, "fetch_output", fetch)
    monkeypatch.setattr("threading.Thread", lambda target, args, **kw: SimpleNamespace(start=lambda: target(*args)))
    store.retry_segment_video(sid, segment)
    assert queries == ["old"] and not submissions
    assert store.load(sid)["videos"][segment]["canResubmitVideo"]
    assert store.recover_inflight_media() == [] and not submissions
    for _ in range(4):
        store.retry_segment_video(sid, segment)
        item = store.load(sid)["videos"][segment]
        assert item["status"] == "error" and "付费积分" in item["error"]
        assert not item["taskId"] and item["version"] == 1
    store.retry_segment_video(sid, segment)
    item = store.load(sid)["videos"][segment]
    assert item["status"] == "done" and item["version"] == item["selectedVersion"] == 1
    assert item["account"] == "original" and (folder.parent / "S01_R01.mp4").read_bytes() == payload
    store.retry_segment_video(sid, segment)
    assert queries == ["old", "success"] and submissions == ["frozen"] * 5 and not uploads
    assert len(list(folder.glob("failed-submission-*.json"))) == 5


def test_unknown_submission_never_reissues_or_switches_accounts(setup):
    q = setup
    account(q, "original", 1)
    account(q, "other", 1)
    q.enqueue_batch("d", [body("A")])
    folder = q.directory("d", "A", 0)
    folder.mkdir(parents=True, exist_ok=True)
    receipt = folder / "trial.json"
    ambiguous = canonical(dict(status="submitting", task=None))
    receipt.write_bytes(ambiguous)
    with q.db() as db:
        db.execute("UPDATE job SET state='待核对',account='original'")
    q.set_default_account("other")
    for resubmit in (True, False):
        with pytest.raises(ValueError):
            q.retry("d", "A", resubmit=resubmit)
    dispatch(q)
    assert receipt.read_bytes() == ambiguous and row(q, "A")["account"] == "original"
    assert not q.running and not q.view("d")["jobs"][0].get("canResubmitVideo")

    store = RemakeStore(q.data)
    folder = remake_compare.run_dir(store, "rmk_unknown", "S01", 1)
    folder.mkdir(parents=True)
    store.save(dict(id="rmk_unknown", step=4, segments=[dict(id="S01", duration=5)],
                    videos={"S01":dict(version=1, status="error", account="original")}))
    (folder / "trial.json").write_bytes(canonical(dict(submitting=True, account="original")))
    with pytest.raises(Rejected, match="不会重复提交"):
        store.retry_segment_video("rmk_unknown", "S01")
    assert not store._video_workers


def test_late_query_does_not_resubmit_after_cancellation(setup):
    q = setup
    q.enqueue_batch("d", [body("A")])
    folder = q.directory("d", "A", 0)
    folder.mkdir(parents=True, exist_ok=True)
    receipt = folder / "trial.json"
    receipt.write_bytes(canonical(dict(task="old", status="query_error", code=806)))
    with q.db() as db:
        db.execute("UPDATE job SET state='待核对',account='original'")
    before = q.view("d")["jobs"][0]
    receipt.write_bytes(canonical(dict(task="old", status="cancelled", code=807)))
    dispatch(q)
    old = receipt.read_bytes()
    response = client(q).post("/api/video/d/A/retry", params=dict(expected=before["retryToken"]))
    after = response.json()["jobs"][0]
    assert after["state"] == "已取消" and after["canResubmitVideo"]
    assert receipt.read_bytes() == old and not list(folder.glob("failed-submission*"))
    current = client(q).post("/api/video/d/A/retry", params=dict(expected=after["retryToken"], resubmit=True))
    assert current.json()["jobs"][0]["state"] == "排队中"

    store = RemakeStore(q.data)
    folder = remake_compare.run_dir(store, "rmk_late", "S01", 1)
    folder.mkdir(parents=True)
    store.save(dict(id="rmk_late", step=4, segments=[dict(id="S01", duration=5)],
                    videos={"S01":dict(version=1, status="error", taskId="old", account="original")}))
    receipt = folder / "trial.json"
    receipt.write_bytes(canonical(dict(taskId="old", account="original")))
    app = FastAPI()
    app.include_router(remakeapi.router(q.data))
    api = TestClient(app)
    before = api.get("/api/remake/sessions/rmk_late").json()["videos"]["S01"]
    assert not before["canResubmitVideo"]
    old = canonical(dict(taskId="old", account="original", cloudFailed=True))
    receipt.write_bytes(old)
    for expected in (before["retryToken"], "running"):
        response = api.post("/api/remake/sessions/rmk_late/videos/S01/retry", params=dict(expected=expected))
        assert response.json()["videos"]["S01"]["canResubmitVideo"]
        assert receipt.read_bytes() == old and not list(folder.glob("failed-submission*"))


@pytest.mark.parametrize("status", [None, "submitted", "query_error", "timed_out"])
def test_missing_task_id_is_not_a_rejection(setup, status):
    q = setup
    q.enqueue("d", "A", [])
    folder = q.directory("d", "A", 0)
    folder.mkdir(parents=True, exist_ok=True)
    if status:
        (folder / "trial.json").write_bytes(canonical(dict(status=status)))
    with q.db() as db:
        db.execute("UPDATE job SET state='待核对',account='original'")
    item = q.view("d")["jobs"][0]
    assert not item.get("canResubmitVideo") and not item.get("canRetryPreparation")
    with pytest.raises(ValueError, match="可能已接单"):
        q.retry("d", "A", expected=item["retryToken"])
    assert row(q, "A")["state"] == "待核对"


def test_legacy_frame_failure_same_writer_without_switch(setup, monkeypatch):
    q = setup
    q.enqueue("d", "A", [])
    folder = q.directory("d", "A", 0).parent
    invalid = actions()
    invalid[0]["after"] = "No original text."
    calls = writer(monkeypatch, [invalid, invalid, actions()], dict(model="original"))
    args = (q.data, "d", SOURCE, [], FRAMES, folder)
    with pytest.raises(h3rework.WriterRevisionError):
        h3rework.compile_revision(*args)
    checkpoint = next(folder.glob("prompt-revisions/*/frame-correction.json"))
    data = json.loads(checkpoint.read_bytes())
    data.pop("attempt")
    checkpoint.write_bytes(canonical(data))
    old = "承接改稿已用完本轮补正。换模型或通道后恢复原任务。" + data["failed"]
    with q.db() as db:
        db.execute("UPDATE job SET state='需处理',error=?", (old,))
    item = q.view("d")["jobs"][0]
    assert "换模型" not in item["error"] and item["canRetryPreparation"]
    assert row(q, "A")["error"] == old
    q.retry("d", "A", expected=item["retryToken"])
    h3rework.compile_revision(*args)
    assert [req.attempt for req in calls] == [1, 2, 3]


def test_legacy_fal_parameter_failure_resubmitted_only_on_explicit_click(queue, monkeypatch):
    enqueue(queue, monkeypatch)
    net = Invalid("submit")
    network(monkeypatch, net)
    source = prepared(1)
    run_job(queue, source, monkeypatch)
    queue.retry("d", "A")
    run_job(queue, source, monkeypatch)
    item = queue.view("d")["jobs"][0]
    assert "未重复提交" in item["error"] and len(net.body) == 1
    assert item["parameterRejected"] and item["canResubmitVideo"]
    queue.retry("d", "A", resubmit=True, expected=item["retryToken"])
    run_job(queue, source, monkeypatch)
    assert len(net.body) == 2
    dispatch(queue)
    assert len(net.body) == 2


def test_remake_restart_after_cancellation_does_not_start_a_worker(tmp_path, monkeypatch):
    store = RemakeStore(tmp_path)
    sid = "rmk_interrupted"
    folder = remake_compare.run_dir(store, sid, "S01", 1)
    folder.mkdir(parents=True)
    receipt = folder / "trial.json"
    old = canonical(dict(taskId="old", account="original", cloudFailed=True))
    receipt.write_bytes(old)
    store.save(dict(id=sid, step=4, segments=[dict(id="S01", duration=5)],
                    videos={"S01":dict(version=1, status="generating", taskId="old", account="original")}))
    monkeypatch.setattr("threading.Thread", lambda **kw: pytest.fail("unexpected submission"))
    assert store.recover_inflight_media() == []
    assert store.load(sid)["videos"]["S01"]["canResubmitVideo"] and receipt.read_bytes() == old
    assert store.recover_inflight_media() == []
    assert not list(folder.glob("failed-submission*"))


@pytest.mark.parametrize("selected", ["original", "other"])
def test_remake_interrupted_upload_reuses_handles_only_for_original_account(setup, monkeypatch, selected):
    q = setup
    for name in ("original", "other"):
        account(q, name, 1)
    q.set_default_account(selected)
    store = RemakeStore(q.data)
    sid = "rmk_upload"
    folder = remake_compare.run_dir(store, sid, "S01", 1)
    folder.mkdir(parents=True)
    store.save(dict(id=sid, step=4, segments=[dict(id="S01", duration=5)],
                    videos={"S01":dict(version=1, status="error", account="original", workflowId="original-workflow")}))
    # Legacy workers saved files before writing the account name to the receipt.
    handles = {"cat_1": "existing-upload"}
    receipt = folder / "trial.json"
    receipt.write_bytes(canonical(dict(files=handles, seed=7)))
    monkeypatch.setattr("threading.Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    item = store.retry_segment_video(sid, "S01")["videos"]["S01"]
    assert json.loads(receipt.read_bytes())["files"] == (handles if selected == "original" else {})
    assert item["version"] == 1 and item["account"] == selected and item["workflowId"] == "original-workflow"


def test_fal_capacity_display_does_not_change_job_or_credentials(queue, monkeypatch):
    enqueue(queue, monkeypatch)
    queue.enqueue("d", "B", [])
    launches = []
    monkeypatch.setattr(queue, "execute", lambda j, *args: launches.append(j["segment"]))
    before = row(queue, "B")
    dispatch(queue)
    assert launches == ["A"]
    monkeypatch.setattr(queue.credentials, "set", lambda *_: pytest.fail("read-only view saved a key"))
    assert "并发已满" in queue.view("d")["jobs"][1]["action"]
    assert row(queue, "B") == before
