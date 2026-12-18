import json
from threading import Event

import pytest

from workbench import videoplan, videosegment
from workbench.videoqueue import VideoQueue


@pytest.fixture
def setup(tmp_path, monkeypatch):
    q = VideoQueue(tmp_path)
    slots = {
        s: [dict(name="猫", protected=True), dict(name="坡", protected=False)]
        for s in "ABCDE"
    }
    monkeypatch.setattr(videoplan, "material", lambda *_: (slots, None))
    return q


def body(seg, deps=None):
    return dict(segment=seg, dependencies=deps or [])


@pytest.mark.parametrize("code, expected", [("807", "已取消"), ("806", "已超时")])
def test_parked_accepted_video_classified_after_restart(setup, monkeypatch, code, expected):
    import time
    from workbench import videobudget

    queue = setup
    account(queue, "first", 1)
    queue.enqueue_batch("d", [body("A"), body("B", [dict(source="A", slot=2, note="ramp", seconds=1)])])
    folder = queue.directory("d", "A", 0)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "trial.json").write_text(json.dumps(dict(task="accepted-A", status="query_error", code=code, error={})))
    (folder / "cloud-task.json").write_text(json.dumps(dict(task="accepted-A", startedAt=time.time()-3000)))
    with queue.db() as db:
        videobudget.reserve(db, "d", "A", 0)
        db.execute("UPDATE job SET state='待核对',account='first' WHERE segment='A'")
    restarted = VideoQueue(queue.data)
    launches = []
    monkeypatch.setattr(restarted, "execute", lambda *args: launches.append(args))
    restarted.dispatch()
    restarted.dispatch()
    result = restarted.view("d")
    item, following = result["jobs"]
    if expected == "已超时":
        assert (item["state"], following["state"]) == ("待核对", "排队中")
        assert launches == [] and not item["cloud"].get("endedAt")
        (folder / "cloud-task.json").write_text(json.dumps(dict(task="accepted-A", startedAt=time.time()-3600)))
        restarted.dispatch()
        result = restarted.view("d")
        item, following = result["jobs"]
    assert (item["state"], following["state"]) == (expected, "排队中")
    assert item["cloud"]["endedAt"] and launches == []
    assert result["budget"]["used"] == 0
    assert result["budget"]["reserved"] == int(expected == "已超时")
    restarted.retry("d", "A")
    receipt = json.loads((folder / "trial.json").read_bytes())
    if expected == "已取消":
        assert receipt["status"] == "retry_ready" and not receipt["task"]
        assert json.loads((folder / "failed-submission.json").read_bytes())["task"] == "accepted-A"
    else:
        assert receipt["task"] == "accepted-A"
    assert restarted.view("d")["jobs"][0]["state"] == ("排队中" if expected == "已取消" else "生成中")
    assert launches == []


@pytest.mark.parametrize("receipt_status, expected", [("cancelled", "已取消"), ("timed_out", "已超时")])
def test_worker_records_video_outcome_without_resubmitting(setup, monkeypatch, receipt_status, expected):
    queue = setup
    account(queue, "first", 1)
    queue.enqueue_batch("d", [body("A")])
    calls = []

    def receive(data, delivery, segment, folder, account, **kwargs):
        folder.mkdir(exist_ok=True, parents=True)
        (folder / "trial.json").write_text(json.dumps(dict(task="accepted-A", status=receipt_status)))
        calls.append(segment)
        raise ValueError(expected)

    monkeypatch.setattr(videosegment, "prepare", lambda *args: ((), []))
    monkeypatch.setattr(videosegment, "generate", receive)
    queue.dispatch()
    for worker in queue.running.values():
        worker.join(2)
    queue.dispatch()
    assert queue.view("d")["jobs"][0]["state"] == expected
    assert calls == ["A"]


def account(q, name, capacity, pool=""):
    q.account(
        name,
        "https://www.runninghub.ai",
        "plus",
        capacity,
        "sample-" + name,
        pool,
        2,
    )


def test_shared_limit_paused_dependency_and_resume(setup, monkeypatch):
    q = setup
    account(q, "first", 2, "shared")
    account(q, "second", 2, "shared")
    dep = dict(source="A", slot=2, note="ramp", seconds=1)
    q.enqueue_batch("d", [body(s, [dep] if s == "B" else []) for s in "ABCDE"])
    q.set_workflow("h3", "874532")
    gate = Event()
    seen = []

    def hold(j, acct, *_):
        seen.append((j["segment"], acct["name"], j["workflow"]))
        gate.wait(3)

    monkeypatch.setattr(q, "execute", hold)
    q.pause("d", True)
    q.dispatch()
    assert not q.running
    q.pause("d", False)
    q.dispatch()
    q.dispatch()
    gate.set()
    for t in q.running.values():
        t.join(2)
    assert set(seen) == {("A", "first", "874532"), ("C", "first", "874532")}
    assert [j["segment"] for j in q.view("d")["jobs"] if j["state"] == "生成中"] == [
        "A",
        "C",
    ]
    assert "sample" not in json.dumps(q.view("d"))


def test_batch_validation_is_atomic(setup):
    q = setup
    for dep in (
        dict(source="B", slot=2, note="self"),
        dict(source="A", slot=1, note="identity"),
        dict(source="A", slot=4, note="gap"),
    ):
        with pytest.raises(ValueError):
            q.enqueue_batch("d", [body("A"), body("B", [dep])])
        assert q.view("d")["jobs"] == []


def test_two_local_reworks_and_third_video_automatic_adoption(setup, monkeypatch):
    q = setup
    account(q, "only", 1)
    q.enqueue_batch(
        "d", [body("A"), body("B", [dict(source="A", slot=2, seconds=1, note="ramp")])]
    )
    changes = []

    def prepare(data, d, s, deps, sources, out, fixes):
        out.mkdir(parents=True, exist_ok=True)
        changes.append(list(fixes))
        return (), []

    monkeypatch.setattr(videosegment, "prepare", prepare)
    import subprocess
    from workbench.storage import file_sha256
    from workbench.videoreview import state_frame

    def generate(data, delivery, segment, out, *args, **kwargs):
        path = out / "result.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color=c=0x00330{len(changes)}:s=64x64:r=12:d=2", str(path)], check=True)
        (out / "trial.json").write_text(json.dumps(dict(status="downloaded", sha256=file_sha256(path))))

    monkeypatch.setattr(videosegment, "generate", generate)
    reviews = []
    def review(data, delivery, segment, out, *args):
        reviews.append(segment)
        record = dict(visualReview=dict(decision="局部返工", reason="落点不连贯", localChange="lower the ramp",
                                        usableStart=0, usableEnd=1))
        (out / "expert").mkdir()
        (out / "expert/visual-review.json").write_text(json.dumps(record))
        return record

    monkeypatch.setattr(videosegment, "review", review)
    for i in range(3):
        q.dispatch()
        for thread in q.running.values():
            thread.join(5)
    jobs = q.view("d")["jobs"]
    history = jobs[0]["reworks"]
    assert [r["number"] for r in history] == [1, 2]
    assert all(r["review"]["reason"] == "落点不连贯" and r["change"] == "lower the ramp" for r in history)
    assert [len(f) for f in changes] == [0, 1, 2]
    assert reviews == ["A", "A"]
    assert [(j["state"], j["round"]) for j in jobs] == [("已采用", 2), ("排队中", 0)]
    source = q.directory("d", "A", 2)
    receipt = json.loads((source / "expert/visual-review.json").read_bytes())
    assert receipt["effectiveCount"] == 3 and receipt["frameTimes"]
    assert state_frame(source / "result.mp4", source, 1, 0, 2) is not None
    resumed=VideoQueue(q.data)
    assert resumed.view("d")["budget"]["counts"] == {"A": 3}
    with resumed.db() as db:
        db.execute("UPDATE job SET state='排队中',adopted=NULL WHERE delivery='d' AND segment='A'")
    for _ in range(2):
        resumed.decide_final_version(dict(delivery="d",segment="A",round=2),"历史待选")
    assert resumed.view("d")["jobs"][0]["state"]=="已采用"
    assert len(changes)==3 and reviews==["A","A"]


def test_unknown_submission_reserves_slot(setup, monkeypatch):
    q = setup
    account(q, "first", 1)
    q.enqueue_batch("d", [body("A"), body("B")])
    with q.db() as db:
        db.execute("UPDATE job SET state='待核对',account='first' WHERE segment='A'")
    q.dispatch()
    assert not q.running


def test_full_default_key_leaves_extra_jobs_queued(setup, monkeypatch):
    q = setup
    account(q, "single", 1)
    account(q, "double", 2)
    q.enqueue_batch("d", [body(s) for s in "ABCDE"])
    gate = Event()
    monkeypatch.setattr(q, "execute", lambda *_: gate.wait(2))
    q.dispatch()
    jobs = q.view("d")["jobs"]
    assert sum(j["account"] == "single" for j in jobs) == 0
    assert sum(j["state"] == "排队中" for j in jobs) == 3
    assert sum(j["account"] == "double" for j in jobs) == 2
    gate.set()
    for t in q.running.values():
        t.join(2)


@pytest.mark.parametrize("unavailable", ["cooldown", "disconnected"])
def test_unavailable_default_does_not_use_another_key(setup, monkeypatch, unavailable):
    import time
    q = setup
    account(q, "personal", 3)
    account(q, "enterprise", 10)
    q.set_default_account("enterprise")
    q.enqueue_batch("d", [body("A")])
    if unavailable == "cooldown":
        with q.db() as db:
            db.execute("INSERT INTO cooldown VALUES(?,?)", ("enterprise", time.time() + 100))
    else:
        key = q.key
        monkeypatch.setattr(q, "key", lambda a: "" if a["name"] == "enterprise" else key(a))
    q.dispatch()
    assert not q.running
    assert q.view("d")["jobs"][0]["state"] == "排队中"


def test_rejected_segment_retries_on_default_and_receives_existing_jobs_on_original(setup, monkeypatch):
    from workbench.storage import canonical, sha256_bytes

    q = setup
    for name in ("personal", "enterprise"):
        account(q, name, 3)
    q.set_default_account("enterprise")
    q.enqueue_batch("d", [body(s) for s in "ABC"])
    out = q.directory("d", "A", 0)
    out.mkdir(parents=True)
    seg = dict(prompt="scene", params=dict(seed=42, instanceType="plus"))
    assets = {"ref": dict(name="image.png", path="ref.png")}
    binding = dict(delivery="d", segment="A", site="https://www.runninghub.ai", workflow="original-workflow",
                   keyFingerprint=sha256_bytes(b"sample-personal")[:16], inputHash=sha256_bytes(canonical([seg, assets])))
    rejection = dict(binding=binding, task=None, status="rejected", code=821, seed=42, files={"ref": "personal-upload"})
    (out / "trial.json").write_text(json.dumps(rejection))
    with q.db() as db:
        db.execute("UPDATE job SET state='需处理',account='personal' WHERE segment='A'")
        db.execute("UPDATE job SET state='生成中',account='personal' WHERE segment='B'")
    q.retry("d", "A")
    selected = {}
    monkeypatch.setattr(q, "execute", lambda job, acct, *_: selected.update({job["segment"]: acct}))
    q.dispatch()
    for worker in q.running.values():
        worker.join()
    assert {s: a["name"] for s, a in selected.items()} == {"A": "enterprise", "B": "personal", "C": "enterprise"}

    calls = []
    class Hub:
        def __init__(self, client, site, key):
            assert key == "sample-enterprise"
        def graph(self, workflow):
            assert workflow == "original-workflow"
            return {}
        def upload(self, name, data):
            calls.append(("upload", data))
            return "enterprise-upload"
        def submit(self, workflow, nodes, instance):
            calls.append(("submit", nodes[0]["fieldValue"]))
            return {"code": 0, "data": {"taskId": "accepted"}}

    monkeypatch.setattr(videosegment, "RunningHub", Hub)
    monkeypatch.setattr(videosegment, "overrides", lambda graph, seg, assets, files, seed, **kw: [dict(fieldValue=files["ref"])])
    monkeypatch.setattr(videosegment, "_receive_submitted", lambda *_: None)
    videosegment.generate(q.data, "d", "A", out, selected["A"], workflow="new-workflow",
                          prepared=(seg, assets, {"ref.png": b"reference"}))
    assert calls == [("upload", b"reference"), ("submit", "enterprise-upload")]
    assert json.loads((out / "failed-submission.json").read_text()) == rejection
    receipt = json.loads((out / "trial.json").read_text())
    assert receipt["task"] == "accepted" and receipt["seed"] == 42
    assert receipt["binding"]["keyFingerprint"] == selected["A"]["fingerprint"]


def test_adoption_adds_missed_binding_only_to_unsent_automatic_targets(setup):
    q = setup
    q.enqueue_batch("d", [body("A"), dict(**body("B"), automatic=True), body("C")])
    future = q.future_refs("d", "A")
    assert list(future) == ["B"]
    note = dict(slot=2, note="use the striped ramp", seconds=1.25)
    report = dict(
        usableStart=0,
        usableEnd=4,
        confirmedCarryForward=[dict(target="B", **note), dict(target="C", **note)],
    )
    q.finish(dict(delivery="d", segment="A"), q.directory("d", "A", 0), report, future)
    jobs = q.view("d")["jobs"]
    assert jobs[0]["state"] == "已采用"
    assert jobs[1]["deps"] == [dict(source="A", **note)]
    assert jobs[2]["deps"] == []


def test_queue_releases_dependent_after_adopted_source(setup, monkeypatch):
    q = setup
    account(q, "only", 1)
    binding = dict(source="A", slot=2, note="use the ramp", seconds=1)
    q.enqueue_batch("d", [body("A"), body("B", [binding])])
    seen = []

    def prepare(data, delivery, segment, deps, sources, out, changes):
        seen.append((segment, list(sources), deps))
        out.mkdir(parents=True, exist_ok=True)
        return (), []

    monkeypatch.setattr(videosegment, "prepare", prepare)
    monkeypatch.setattr(videosegment, "generate", lambda *a, **k: None)
    monkeypatch.setattr(
        videosegment, "review", lambda *a, **k: dict(visualReview=dict(decision="采用"))
    )
    for _ in range(3):
        q.dispatch()
        for t in q.running.values():
            t.join(2)
    assert seen == [("A", [], []), ("B", ["A"], [binding])]
    assert all(j["state"] == "已采用" for j in q.view("d")["jobs"])


def test_publish_then_parallel_music_and_video_then_one_finecut(tmp_path, monkeypatch):
    from workbench import productionmusic

    q = VideoQueue(tmp_path)
    ep = {
        "scope": "full",
        "segments": [{"id": "A"}, {"id": "B"}],
        "workbench": {
            "adopted": {"publish": "v1"},
            "page": {
                "publish": {
                    "fields": [
                        ["title", "", "", "film"],
                        ["suno-style", "", "", "90 BPM"],
                    ]
                }
            },
        },
    }
    monkeypatch.setattr(
        videoplan, "material", lambda *_: ({"A": [], "B": []}, lambda _: ep)
    )
    account(q, "personal", 3)
    account(q, "both", 2)
    q.set_default_account("both")
    ep["workbench"]["adopted"]["publish"] = None
    with pytest.raises(ValueError, match="发布文案"):
        q.enqueue_batch("d", [body("A"), body("B")], whole_episode=True)
    ep["workbench"]["adopted"]["publish"] = "v1"
    gate = Event()
    monkeypatch.setattr(q, "execute", lambda *_: gate.wait(2))
    monkeypatch.setattr(productionmusic, "generate", lambda *_: gate.wait(2))
    q.enqueue_batch("d", [body("A"), body("B")], whole_episode=True)
    q.enqueue_batch("d", [body("A"), body("B")], whole_episode=True)
    q.dispatch()
    assert set(q.running) == {("d", None), ("d", "A")}
    gate.set()
    for t in q.running.values():
        t.join(2)
    audio = tmp_path / "music.wav"
    audio.write_bytes(b"fixture")
    with q.db() as db:
        db.execute("UPDATE soundtrack SET audio='music.wav',state='已就绪'")
        productionmusic.advance(q, db)
        assert db.execute("SELECT handoff FROM soundtrack").fetchone()[0] is None
        for seg in ("A", "B"):
            folder = q.directory("d", seg, 0)
            (folder / "expert").mkdir(parents=True)
            (folder / "result.mp4").write_bytes(b"sample")
            (folder / "expert/visual-review.json").write_text(
                json.dumps(
                    {
                        "evidence": {"sha256": "sample"},
                        "visualReview": {"usableStart": 0, "usableEnd": 2},
                    }
                )
            )
            db.execute(
                "UPDATE job SET state='已采用',adopted=? WHERE segment=?",
                (str(folder.relative_to(q.data)), seg),
            )
        productionmusic.advance(q, db)
        handoff = db.execute("SELECT handoff FROM soundtrack").fetchone()[0]
        assert [
            c["segment"] for c in json.loads((q.data / handoff).read_bytes())["clips"]
        ] == ["A", "B"]
        productionmusic.advance(q, db)
        assert db.execute("SELECT handoff FROM soundtrack").fetchone()[0] == handoff


def test_suno_uses_published_fields_and_fetches_audio(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from io import BytesIO
    import wave
    import httpx
    from pathlib import Path
    from workbench import productionmusic

    q = VideoQueue(tmp_path)
    spec = dict(
        title="Test",
        workflow="874533",
        style="100 BPM",
        exclude="vocals",
        seed=20,
        segments=["A"],
        publish="v1",
    )
    with q.db() as db:
        db.execute(
            "INSERT INTO soundtrack(delivery,brief,state,account) VALUES('d',?,'生成中','both')",
            (json.dumps(spec),),
        )
    buf = BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        w.writeframes(bytes(1600))
    graph = json.loads(
        (Path(__file__).resolve().parents[2] / "工作流/suno v5.5_api.json").read_bytes()
    )
    calls = []

    def handler(req):
        if req.url.path.endswith("getJsonApiFormat"):
            return httpx.Response(200, json={"data": {"prompt": json.dumps(graph)}})
        if req.url.path.endswith("create"):
            body = json.loads(req.content)
            calls.append(body)
            return httpx.Response(200, json={"code": 0, "data": {"taskId": "21"}})
        if req.url.path.endswith("outputs"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {"nodeId": "49", "fileUrl": "https://media.invalid/sample.wav"}
                    ],
                },
            )
        return httpx.Response(200, content=buf.getvalue())

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(productionmusic.httpx, "Client", lambda **kw: client)
    productionmusic.generate(
        q,
        dict(delivery="d"),
        dict(site="https://www.runninghub.ai", key="example-key", instance="default"),
    )
    music = q.view("d")["music"]
    assert (
        music["state"] == "已就绪"
        and (q.data / music["audio"]).read_bytes() == buf.getvalue()
    )
    assert (
        len(calls) == 1
        and calls[0]["workflowId"] == spec["workflow"]
        and "workflow" not in calls[0]
    )
    assert calls[0]["nodeInfoList"][0]["fieldValue"] == "100 BPM\nAvoid: vocals"
    assert all(node["fieldName"] != "title" for node in calls[0]["nodeInfoList"])


@pytest.mark.parametrize("count", [1, 2, 7])
def test_concurrent_rounds_allow_one_first_and_two_reworks_per_segment(tmp_path, count):
    from concurrent.futures import ThreadPoolExecutor
    from workbench import videobudget

    queue = VideoQueue(tmp_path)
    segments = [f"S{i}" for i in range(count)]
    with queue.db() as db:
        videobudget.register(queue, db, "first", segments)
        db.execute(
            "INSERT INTO video_scope SELECT 'alternate',episode,segments FROM video_scope"
        )

    def spend(delivery, seg, n):
        with queue.db() as db:
            return videobudget.reserve(db, delivery, seg, n)

    for seg in segments:
        assert spend("first", seg, 0) == ""
    with ThreadPoolExecutor(max_workers=3) as pool:
        for n in (1, 2):
            assert all(pool.map(lambda seg: spend("alternate", seg, n), segments))
            with queue.db() as db:
                for seg in segments:
                    videobudget.mark(db, "first", seg, n - 1, "success")
            assert list(pool.map(lambda seg: spend("first", seg, n), segments)) == [""] * count
    with VideoQueue(tmp_path).db() as db:
        budget = videobudget.limits(db, "alternate")
        assert budget["used"] == count * 2 and budget["reserved"] == count
        assert budget["limit"] == count * 3 and budget["reworkLimit"] == count * 2
        for seg in segments:
            videobudget.mark(db, "first", seg, 2, "success")
            assert videobudget.reserve(db, "alternate", seg, 3)
            assert not videobudget.reserve(db, "first", seg, 2)
        completed = videobudget.limits(db, "alternate")
        assert completed["used"] == count * 3
        assert completed["reworkUsed"] == count * 2
        assert completed["reserved"] == 0


def test_publish_triggers_once_without_browser_and_music_cannot_regenerate(
    tmp_path, monkeypatch
):
    from helpers import Env
    from workbench import filmauto, videoapi
    from workbench.errors import Rejected

    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000], "G02": [8000]}, deliver=False)
    wb = env.wb
    q = VideoQueue(wb.store.root)
    with env.db() as db:
        assert (
            db.execute(
                "SELECT state FROM film_start WHERE episode_id=?", (case["eid"],)
            ).fetchone()[0]
            == "待开工"
        )
    monkeypatch.setattr(videoplan, "plan", lambda *args: [])
    filmauto.advance(wb, q)
    filmauto.advance(wb, q)
    with env.db() as db:
        start = db.execute(
            "SELECT * FROM film_start WHERE episode_id=?", (case["eid"],)
        ).fetchone()
        assert start["state"] == "已开工", start["error"]
    d = start["delivery"]
    assert len(q.view(d)["jobs"]) == 2 and q.view(d)["music"]["state"] == "排队中"
    from workbench import productionmusic
    with q.db() as db:
        db.execute("UPDATE soundtrack SET state='云端失败',task='original',attempted=1,error='云端确认本次配乐生成失败'")
        productionmusic.advance(q, db)
        assert tuple(
            db.execute("SELECT state,task,attempted FROM soundtrack").fetchone()
        ) == ("排队中", None, 0)
    assert (q.root / d / "music" / "failed-submission-original.json").is_file()
    with q.db() as db:
        db.execute("UPDATE soundtrack SET state='云端失败',task='second',attempted=1,error='云端确认本次配乐生成失败'")
        productionmusic.advance(q, db)
        assert db.execute("SELECT state FROM soundtrack").fetchone()[0] == "排队中"
        db.execute("UPDATE soundtrack SET state='云端失败',task='third',attempted=1,error='云端确认本次配乐生成失败'")
        productionmusic.advance(q, db)
        assert db.execute("SELECT state FROM soundtrack").fetchone()[0] == "云端失败"
    route = next(
        r for r in videoapi.router(q, False).routes if r.path.endswith("/bgm/retry")
    )
    route.endpoint(d)
    with q.db() as db:
        assert tuple(
            db.execute("SELECT state,task,attempted FROM soundtrack").fetchone()
        ) == ("排队中", None, 0)
        db.execute("UPDATE soundtrack SET state='待核对',task=NULL,attempted=1")
    with pytest.raises(Rejected):
        route.endpoint(d)


@pytest.mark.parametrize("failure", ["timeout", "network", "authentication"])
def test_expert_film_start_recovers_from_planning_failure(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from helpers import Env
    from workbench import filmauto
    from workbench.executors.base import ExecOutcome

    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000], "G02": [8000]}, deliver=False)
    eid = case["eid"]
    env.wb.set_cooperation_mode(eid, "expert", "advanced")
    queue = VideoQueue(env.wb.store.root)
    calls = []
    def request(req):
        calls.append(req)
        assert "阿福发现抽屉" in req.prompt and "G02" in req.prompt
        if len(calls) == 1:
            return ExecOutcome(False, error_class=failure, diagnostic=failure)
        return ExecOutcome(True, structured={"decisions": [dict(target=s, decision="独立生成", reason="已有参考足够", dependencies=[]) for s in ("G01", "G02")]})
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=request), {}, {}, None))
    clock = [1000]
    monkeypatch.setattr(filmauto, "time", SimpleNamespace(time=lambda: clock[0]))
    filmauto.advance(env.wb, queue)
    with env.db() as db:
        receipt = db.execute("SELECT * FROM film_start_recovery WHERE episode_id=?", (eid,)).fetchone()
        state = db.execute("SELECT state FROM film_start WHERE episode_id=?", (eid,)).fetchone()[0]
    assert receipt["attempts"] == 1
    delivery = receipt["delivery"]
    assert not queue.view(delivery)["jobs"]
    # Reopen the queue as after restart. Unchanged invalid inputs must not resubmit.
    queue = VideoQueue(env.wb.store.root)
    filmauto.advance(env.wb, queue)
    assert len(calls) == 1
    if failure == "authentication":
        assert state == "开工受阻" and receipt["retry_at"] is None
        clock[0] += 1000
        filmauto.advance(env.wb, queue)
        assert len(calls) == 1
        return
    assert state == "等待自动重试" and receipt["retry_at"] > clock[0]
    clock[0] = receipt["retry_at"]
    if failure == "network":
        queue.pause(delivery, True)
        filmauto.advance(env.wb, queue)
        assert len(calls) == 1
        queue.pause(delivery, False)
    filmauto.advance(env.wb, queue)
    filmauto.advance(env.wb, queue)
    assert len(calls) == 2
    with env.db() as db:
        assert tuple(db.execute("SELECT state,error,delivery FROM film_start WHERE episode_id=?", (eid,)).fetchone()) == ("已开工", "", delivery)
    with queue.db() as db:
        assert db.execute("SELECT count(*) FROM job WHERE delivery=?", (delivery,)).fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM soundtrack WHERE delivery=?", (delivery,)).fetchone()[0] == 1


def test_old_account_binding_migrates_and_subsequent_key_edits_are_independent(
    tmp_path,
):
    import sqlite3
    from workbench.storage import sha256_bytes

    q = VideoQueue(tmp_path)
    q.root.mkdir()
    with sqlite3.connect(q.root / "queue.sqlite") as db:
        db.execute(
            "CREATE TABLE account(name TEXT PRIMARY KEY,site TEXT,workflow TEXT,instance TEXT,"
            "capacity INTEGER,pool TEXT,pool_capacity INTEGER,fingerprint TEXT UNIQUE)"
        )
        db.execute(
            "INSERT INTO account VALUES('legacy','https://www.runninghub.ai','101','plus',1,'',1,?)",
            (sha256_bytes(b"sample")[:16],),
        )
    assert q.workflows()[0]["workflow"] == "101"
    q.set_workflow("h3", "202")
    account(q, "new", 2)
    q.account("legacy", "https://www.runninghub.ai", "plus", 3)
    assert all("workflow" not in a for a in q.accounts())
    assert VideoQueue(tmp_path).workflows()[0]["workflow"] == "202"


def test_downloaded_h3_round_uses_original_workflow_after_switch(tmp_path):
    from workbench.storage import sha256_bytes, canonical

    seg = {"params": {"seed": 1}}
    account = {"key": "sample", "site": "https://www.runninghub.ai"}
    video = b"prior download"
    (tmp_path / "result.mp4").write_bytes(video)
    binding = dict(
        site=account["site"],
        workflow="101",
        keyFingerprint=sha256_bytes(b"sample")[:16],
        delivery="d",
        segment="A",
        inputHash=sha256_bytes(canonical([seg, {}])),
    )
    (tmp_path / "trial.json").write_text(
        json.dumps(
            dict(
                binding=binding,
                task="original",
                seed=1,
                status="downloaded",
                sha256=sha256_bytes(video),
            )
        )
    )
    videosegment.generate(
        tmp_path, "d", "A", tmp_path, account, workflow="202", prepared=(seg, {}, {})
    )
    assert json.loads((tmp_path / "trial.json").read_bytes())["task"] == "original"


def test_suno_description_counts_exclusions_and_keeps_final_cue():
    from workbench.productionmusic import description

    spec=dict(style="132 BPM, pizzicato strings, " + "playful groove, "*24 + "warm comedic outro",
              exclude="vocals, lyrics, dark horror")
    text=description(spec)
    assert len(text)<=400 and text.startswith("132 BPM") and "warm comedic outro" in text and text.endswith("dark horror")


def test_only_successful_rounds_count_and_unknown_submissions_keep_their_slot(tmp_path):
    from workbench import videobudget as budget

    q = VideoQueue(tmp_path)
    with q.db() as db:
        budget.register(q, db, "d", ["A", "B"])
        assert budget.reserve(db, "d", "A", 0) == ""
        assert budget.limits(db, "d")["used"] == 0
        assert budget.limits(db, "d")["reserved"] == 1
        budget.mark(db, "d", "A", 0, "failed")
        assert budget.limits(db, "d")["reserved"] == budget.limits(db, "d")["used"] == 0
        assert budget.reserve(db, "d", "A", 0) == ""
        budget.mark(db, "d", "A", 0, "success")
        budget.mark(db, "d", "A", 0, "success")
        assert budget.limits(db, "d")["used"] == 1
        assert budget.limits(db, "d")["reserved"] == 0
        assert budget.reserve(db, "d", "A", 1) == ""
        assert budget.reserve(db, "d", "A", 2)
        budget.mark(db, "d", "A", 1, "success")
        assert budget.reserve(db, "d", "A", 2) == ""
        budget.mark(db, "d", "A", 2, "success")
        assert budget.reserve(db, "d", "A", 3)
        assert budget.reserve(db, "d", "A", 4)
        assert budget.reserve(db, "d", "B", 0) == ""


def test_continuity_plan_and_queue_accept_consecutive_appends_in_any_order(setup):
    slots = {s: [dict(name="九宫格", protected=True)] for s in "ABC"}
    deps = [dict(source=s, target="C", slot=n, note="状态") for s, n in [("B", 3), ("A", 2)]]
    assert videoplan.validate_plan(slots, deps) == deps
    for invalid in [[dict(deps[0], slot=1)], [deps[0]], [deps[1], deps[1]], [dict(deps[1], source="C")],
                    [dict(deps[1], slot=10)], [dict(deps[1], target="missing")]]:
        with pytest.raises(ValueError):
            videoplan.validate_plan(slots, invalid)
    assert videoplan.validate_plan(slots, []) == []


def test_late_multiple_appends_and_existing_reservations(setup):
    q = setup
    q.enqueue_batch("d", [body("A"), body("B"), dict(**body("C", [
        dict(source="A", slot=3, note="已预排")]), automatic=True)])
    future = q.future_refs("d", "B")
    assert future["C"]["planned"][0]["slot"] == 3
    review = dict(usableStart=0, usableEnd=2, confirmedCarryForward=[
        dict(target="C", slot=n, seconds=1, note="状态") for n in (5, 4, 3)])
    q.finish(dict(delivery="d", segment="B"), q.directory("d", "B", 0), review, future)
    deps = q.view("d")["jobs"][-1]["deps"]
    assert [(d["source"], d["slot"]) for d in deps] == [("A", 3), ("B", 4), ("B", 5)]


def test_planner_asks_expert_once_for_invalid_slot_then_reuses_reply(tmp_path, monkeypatch):
    from types import SimpleNamespace
    calls = []
    def reply(req):
        calls.append(req)
        return SimpleNamespace(ok=True, structured={"decisions": [
            dict(target="A", decision="独立生成", reason="开场", dependencies=[]),
            dict(target="B", decision="等待来源", reason="门状态", dependencies=[
                dict(source="A", slot=2 if len(calls)==2 else 4, note="门", shots=["S2"], insufficient="没有实际开度", impact="接点错误")])]})
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"A":[],"B":[dict(name="grid",protected=True)]},
        lambda _: dict(shootingSegments=[],shots=[dict(id="S2",segment="B")],segments=[])))
    monkeypatch.setattr(videoplan, "episode_expert", lambda *_: (SimpleNamespace(start=reply),{}, {},None))
    for _ in range(2):
        assert videoplan.plan(tmp_path,"d",tmp_path)[0]["slot"]==2
    assert len(calls)==2 and "连续追加" in calls[1].prompt and calls[1].attempt==2


def test_limit_selects_an_actual_version_and_can_preserve_full_dialogue(setup,monkeypatch):
    from workbench import videoreview
    from workbench.storage import file_sha256
    q=setup
    q.enqueue_batch("d",[body("A")])
    folder=q.directory("d","A",0)
    (folder/"expert").mkdir(parents=True)
    (folder/"result.mp4").write_bytes(b"reviewed-original")
    review=dict(decision="局部返工",reason="图像承接不佳",usableStart=0,usableEnd=0)
    receipt=folder/"expert/visual-review.json"
    receipt.write_text(json.dumps(dict(media={"format":{"duration":"3.5"}},
        evidence=dict(sha256=file_sha256(folder/"result.mp4"),brief=dict(script=[{"dialogue":"Wait!"}])),
        visualReview=review,independentReview=review)))
    def choose(data,delivery,role,purpose,folder,prompt,schema):
        assert role=="expert" and purpose=="limit_decision" and "承接不佳" in prompt
        return dict(result=dict(round=0,action="保留全段交精剪",reason="保留这句对白，精剪处理转场"))
    monkeypatch.setattr(videoreview,"media_verdict",choose)
    q.decide_final_version(dict(delivery="d",segment="A",round=0),"返工名额已用完")
    with q.db() as db:
        row=db.execute("SELECT state,adopted FROM job").fetchone()
    assert row['state']=="已采用" and q.data/row['adopted']==folder
    saved=json.loads(receipt.read_text())
    assert saved['visualReview']['usableEnd']==3.5 and saved['independentReview']['usableEnd']==0


def test_downloaded_review_waits_for_its_retry_deadline(setup):
    import time
    q=setup
    q.enqueue_batch("d",[body("A")])
    job=dict(delivery="d",segment="A",round=0)
    q.defer_media(job,"审片中","评审连接超时")
    q.dispatch()
    assert not q.running
    with q.db() as db:
        assert db.execute("SELECT state FROM job").fetchone()[0]=="审片中"
        assert db.execute("SELECT until FROM media_retry").fetchone()[0]>time.time()


def test_music_handoff_recovers_without_regenerating_or_ignoring_pause(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from workbench import productionmusic
    q=VideoQueue(tmp_path)
    now=[100]
    calls=[]
    def handoff(queue,db,row):
        calls.append((row["task"],row["audio"]))
        if len(calls)==1:
            raise OSError("暂时无法读取配乐文件")
        db.execute("UPDATE soundtrack SET state='已就绪',handoff='finecut/inputs.json' WHERE delivery='d'")
    monkeypatch.setattr(productionmusic,"prepare_handoff",handoff)
    monkeypatch.setattr(productionmusic,"time",SimpleNamespace(time=lambda:now[0]))
    with q.db() as db:
        db.execute("INSERT INTO soundtrack(delivery,brief,state,audio,task) VALUES('d','{}','已就绪','original.wav','original-task')")
        productionmusic.advance(q,db)
        productionmusic.advance(q,db)
    now[0]+=120
    q=VideoQueue(tmp_path)
    q.pause("d",True)
    with q.db() as db:
        productionmusic.advance(q,db)
    assert calls==[("original-task","original.wav")]
    q.pause("d",False)
    with q.db() as db:
        productionmusic.advance(q,db)
        productionmusic.advance(q,db)
        assert db.execute("SELECT handoff FROM soundtrack").fetchone()[0]=="finecut/inputs.json"
    assert calls==[("original-task","original.wav")]*2


def test_resume_writer_before_submission_without_restarting_other_jobs(setup, monkeypatch):
    from workbench.h3rework import WriterRevisionError

    q = setup
    q.enqueue_batch("d", [body(s) for s in "ABC"])
    with q.db() as db:
        db.execute("UPDATE job SET state='需处理',round=1,error='写稿人补修后仍未通过：缺镜号'")
        db.execute("UPDATE job SET error='云端任务需要核对' WHERE segment='C'")
    submitted = q.directory("d", "B", 1)
    submitted.mkdir(parents=True)
    (submitted / "trial.json").write_text(json.dumps({"task":"existing"}))
    q.pause("d", True)
    q.dispatch()
    with q.db() as db:
        assert db.execute("SELECT state FROM job WHERE segment='A'").fetchone()[0] == "需处理"
    q.pause("d", False)
    q.dispatch()
    with q.db() as db:
        rows = {r["segment"]:dict(r) for r in db.execute("SELECT * FROM job")}
    assert [(rows[s]["state"], rows[s]["round"]) for s in "ABC"] == [("排队中",1),("需处理",1),("需处理",1)]

    def invalid(*args):
        raise WriterRevisionError("写稿人补修后仍未通过：仍缺一镜")
    monkeypatch.setattr(videosegment, "prepare", invalid)
    q.execute(rows["A"], {}, [], {})
    with q.db() as db:
        job = db.execute("SELECT * FROM job WHERE segment='A'").fetchone()
        retry = db.execute("SELECT * FROM media_retry WHERE segment='A'").fetchone()
    assert (job["state"], job["round"], retry["round"], retry["attempts"]) == ("排队中",1,1,1)
    assert "等待自动重试" in job["error"]
    assert not (q.directory("d","A",1) / "trial.json").exists()


@pytest.mark.parametrize("channel,model,label", [
    ("fal", "alibaba/happy-wan/reference-to-video", "HappyWan"),
    ("h3", "h3", "H3"),
    ("api-abc", "studio/other-video", "studio/other-video"),
])
def test_video_receipt_uses_submitted_channel_on_replay(setup, channel, model, label):
    from workbench import filmconversation

    q = setup
    q.enqueue_batch("d", [body("A")])
    with q.db() as db:
        db.execute("INSERT OR REPLACE INTO video_route VALUES (?,?,?,9)", ("d", channel, model))
        db.execute("UPDATE job SET state='生成中',round=1 WHERE delivery='d'")
    for number in (0, 1):
        folder = q.directory("d", "A", number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder/"cloud-task.json").write_text(json.dumps(dict(
            task=str(number), startedAt=10+number, phase="正在生成", observedOnly=False)))
    status = q.view("d")
    feed = filmconversation.messages(q, "d", "package", status)
    assert [m["text"] for m in feed] == [label+" 已接单"] * 2
    assert status["jobs"][0]["action"].startswith(label+" 已接单，")
    assert filmconversation.messages(q, "d", "package", q.view("d")) == feed
    (folder/"cloud-task.json").write_text(json.dumps(dict(task="1", startedAt=11, observedOnly=True)))
    replay = filmconversation.messages(q, "d", "package", q.view("d"))
    assert replay[-1]["text"] == "已开始跟踪视频任务"
    assert not (folder/"trial.json").exists()


def test_conversation_replays_saved_steps_and_separates_review_from_decision(setup):
    from workbench import filmconversation, production_steps

    q = setup
    q.enqueue_batch("d", [body("A")])
    folder = q.directory("d", "A", 0)
    production_steps.save_step(folder, "独立评审正在审本版视频")
    production_steps.save_step(folder, "独立评审正在审本版视频")
    review = folder / "expert"
    review.mkdir()
    (review/"independent-review.json").write_text(json.dumps({
        "visualReview":{"reason":"镜头接得上"}, "evidence":{"expert":{"provider":"codex"}}}))
    production_steps.save_step(folder, "专家正在决定采用、剪辑或重拍")
    (review/"video_decision.json").write_text(json.dumps({"result":{"action":"采用","reason":"可直接剪用"}}))
    status = q.view("d")
    feed = filmconversation.messages(q, "d", "package", status)
    assert [m["text"] for m in feed] == ["独立评审正在审本版视频","镜头接得上","专家正在决定采用、剪辑或重拍","可直接剪用"]
    assert [m["role"] for m in feed] == ["独立评审","独立评审","专家","专家"]
    assert feed == filmconversation.messages(q, "d","package",status)
    assert not filmconversation.messages(q, "d","finecut",status)


def test_recut_preserves_first_decision_in_conversation(setup):
    from workbench import filmconversation

    folder = setup.root/"d/finecut/成片复核"
    folder.mkdir(parents=True)
    path = folder/"finecut_decision.json"
    path.write_text(json.dumps({"result":{"action":"revise","reason":"第2段提前切"}}))
    filmconversation.keep_previous_reply(path)
    filmconversation.keep_previous_reply(path)
    path.write_text(json.dumps({"result":{"action":"adopt","reason":"剪点已对齐"}}))
    messages = filmconversation.messages(setup, "d", "finecut", {})
    assert [m["text"] for m in messages] == ["第2段提前切","剪点已对齐"]


def test_end_production_migrates_old_control_table_and_blocks_restart(setup):
    import sqlite3

    q = setup
    q.enqueue_batch("d", [body("A"), body("B")])
    adopted_dir = q.directory("d", "A", 0)
    adopted_dir.mkdir(parents=True)
    with q.db() as db:
        db.execute(
            "UPDATE job SET state='已采用',adopted=? WHERE delivery='d' AND segment='A'",
            (str(adopted_dir.relative_to(q.data)),),
        )
    # Simulate an older queue.sqlite whose episode_control lacks the ended column.
    raw = sqlite3.connect(q.root / "queue.sqlite")
    raw.execute("DROP TABLE episode_control")
    raw.execute("CREATE TABLE episode_control(delivery TEXT PRIMARY KEY, paused INTEGER)")
    raw.execute("INSERT INTO episode_control VALUES('d', 0)")
    raw.commit()
    raw.close()

    q.end("d")
    q.end("d")  # idempotent
    view = q.view("d")
    assert view["ended"] is True and view["paused"] is True
    by_seg = {j["segment"]: j for j in view["jobs"]}
    assert by_seg["A"]["state"] == "已采用"
    assert by_seg["B"]["state"] == "已结束"
    with pytest.raises(ValueError, match="已结束"):
        q.pause("d", False)
    with pytest.raises(ValueError, match="已结束"):
        q.retry("d", "B")
    with pytest.raises(ValueError, match="已结束"):
        q.enqueue_batch("d", [body("B")])


def test_late_video_receipt_and_review_after_end_do_not_restart_or_advance(setup, monkeypatch):
    q = setup
    q.enqueue_batch("d", [body("A"), body("B", [{"source": "A", "slot": 2, "note": "接动作"}])])
    with q.db() as db:
        db.execute("UPDATE job SET state='生成中',account='acc' WHERE delivery='d' AND segment='A'")
        job_a = dict(db.execute("SELECT * FROM job WHERE delivery='d' AND segment='A'").fetchone())

    review_called = []
    monkeypatch.setattr(videosegment, "prepare", lambda *a, **kw: ({}, []))

    def late_generate(data, delivery, segment, out, account, **kw):
        out.mkdir(parents=True, exist_ok=True)
        (out / "result.mp4").write_bytes(b"late-mp4")
        q.end(delivery)

    monkeypatch.setattr(videosegment, "generate", late_generate)
    monkeypatch.setattr(videosegment, "review", lambda *a, **kw: review_called.append(1) or {"visualReview": {"decision": "采用"}})

    q.execute(dict(job_a, workflow="wf"), {"name": "acc", "key": "k"}, [], {})
    assert not review_called
    assert (q.directory("d", "A", 0) / "result.mp4").is_file()
    by_seg = {j["segment"]: j for j in q.view("d")["jobs"]}
    assert by_seg["A"]["state"] == "已结束"
    assert by_seg["B"]["state"] == "已结束"

    # Also test a late review verdict (asking for rework) arriving after director ended production.
    q2 = setup
    with q2.db() as db:
        db.execute("DELETE FROM episode_control")
        db.execute("UPDATE job SET state='审片中',round=0,error='' WHERE delivery='d' AND segment='A'")
        db.execute("UPDATE job SET state='排队中',error='' WHERE delivery='d' AND segment='B'")
        job_a2 = dict(db.execute("SELECT * FROM job WHERE delivery='d' AND segment='A'").fetchone())

    def late_review(*a, **kw):
        q2.end("d")
        return {"visualReview": {"decision": "局部返工", "localChange": "重拍第1镜", "usableStart": 0, "usableEnd": 5}}

    monkeypatch.setattr(videosegment, "review", late_review)
    q2.execute(dict(job_a2, workflow="wf"), {"name": "acc", "key": "k"}, [], {})
    q2.dispatch()
    by_seg2 = {j["segment"]: j for j in q2.view("d")["jobs"]}
    assert by_seg2["A"]["state"] == "已结束"
    assert by_seg2["A"]["round"] == 0
    assert by_seg2["B"]["state"] == "已结束"
    assert not q2.running


def test_late_music_receipt_and_finecut_after_end_do_not_advance(setup, monkeypatch):
    from workbench import filmedit, productionmusic

    q = setup
    q.enqueue_batch("d", [body("A")])
    with q.db() as db:
        db.execute(
            "INSERT INTO soundtrack(delivery,brief,state,account,task) VALUES('d',?,'生成中','acc','m1')",
            (json.dumps({"publish": "pub1", "segments": ["A"], "title": "T", "style": "Piano", "exclude": "", "seed": 1}),),
        )
        music_job = dict(db.execute("SELECT delivery,state,account FROM soundtrack WHERE delivery='d'").fetchone(), segment=None)

    def fake_fetch(hub, task, pending, node, **kw):
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_bytes(b"audio-bytes")
        q.end("d")
        return {"code": "0", "data": []}

    monkeypatch.setattr(productionmusic, "fetch_output", fake_fetch)
    monkeypatch.setattr(
        productionmusic.subprocess,
        "check_output",
        lambda *a, **kw: json.dumps({"streams": [{"codec_type": "audio"}], "format": {"duration": "30", "format_name": "mp3"}}).encode(),
    )
    productionmusic.generate(q, music_job, {"name": "acc", "site": "https://www.runninghub.cn", "instance": "plus", "key": "k", "pool": ""})
    with q.db() as db:
        productionmusic.advance(q, db)
        row = dict(db.execute("SELECT * FROM soundtrack WHERE delivery='d'").fetchone())
    assert row["state"] == "已结束"
    assert row["audio"] and (q.data / row["audio"]).is_file()
    assert row["handoff"] is None

    # Late finecut completion after director ends production must preserve previous final.mp4.
    cut_dir = q.root / "d" / "finecut"
    cut_dir.mkdir(parents=True, exist_ok=True)
    inputs = cut_dir / "inputs.json"
    inputs.write_text(json.dumps({"delivery": "d", "publish": "pub1", "clips": [{"segment": "A", "video": "v.mp4", "review": {"usableStart": 0, "usableEnd": 5}}], "bgm": row["audio"]}))
    old_final = cut_dir / "final.mp4"
    old_final.write_bytes(b"old-published-mp4")
    (cut_dir / "render.json").write_text(json.dumps({"revision": "old", "state": "已出片", "published": "old"}))
    with q.db() as db:
        db.execute("DELETE FROM episode_control")
        db.execute("UPDATE soundtrack SET state='已就绪',handoff=? WHERE delivery='d'", (str(inputs.relative_to(q.data)),))

    class FakeWB:
        def __init__(self, path):
            self.db_path = path

    db_path = q.data / "wb-finecut.sqlite"
    import sqlite3
    with sqlite3.connect(db_path) as wbdb:
        wbdb.execute("CREATE TABLE finecut_edit(turn TEXT PRIMARY KEY, delivery TEXT, edits TEXT)")
        wbdb.execute("CREATE TABLE free_turn(id TEXT PRIMARY KEY, text TEXT)")
        wbdb.execute("CREATE TABLE project(id TEXT PRIMARY KEY, config_id TEXT)")
        wbdb.execute("CREATE TABLE episode(id TEXT PRIMARY KEY, project_id TEXT)")
        wbdb.execute("CREATE TABLE delivery(id TEXT PRIMARY KEY, episode_id TEXT, relpath TEXT)")
        wbdb.execute("INSERT INTO project VALUES('p1','general')")
        wbdb.execute("INSERT INTO episode VALUES('e1','p1')")
        wbdb.execute("INSERT INTO delivery VALUES('d','e1','pkg')")
        wbdb.commit()

    def fake_verdict(*a, **kw):
        (cut_dir / "rendering.mp4").write_bytes(b"new-mp4")
        q.end("d")
        return {"result": {"reply": "ok", "edits": []}}

    monkeypatch.setattr("workbench.videoreview.media_verdict", fake_verdict)
    monkeypatch.setattr("workbench.videoreview.verify_movie", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(filmedit, "render", lambda *a, **kw: (cut_dir / "rendering.mp4").write_bytes(b"new-mp4"))
    monkeypatch.setattr(filmedit, "script_material", lambda *a, **kw: ({}, set()))

    filmedit.advance(FakeWB(db_path), q)
    assert old_final.read_bytes() == b"old-published-mp4"
    receipt = filmedit.status(cut_dir)
    assert receipt["state"] == "已结束"
    assert receipt["published"] == "old"


def test_unified_end_aligns_frontend_continuous_and_backend_video_queue(tmp_path):
    from fastapi.testclient import TestClient
    from helpers import Env
    from workbench import filmauto
    from workbench.app import create_app
    from workbench.db import transaction
    from workbench.storage import canonical, file_sha256, sha256_bytes
    from workbench.videoqueue import VideoQueue

    env = Env(tmp_path)
    wb = env.wb
    pid, eid = env.new_episode()

    def make_pkg(did, pub_id="vpub"):
        pkg = wb.store.root / "packages" / did
        pkg.mkdir(parents=True)
        ep_path = pkg / "episode.json"
        ep_path.write_text(json.dumps({
            "scope": "full",
            "assets": [],
            "segments": [{"id": "SEG01", "references": []}],
            "workbench": {"adopted": {"publish": pub_id}, "page": {"publish": {"fields": [["title", "", "", "T"], ["suno-style", "", "", "Piano"]]}}},
        }))
        manifest = {"deliveryId": did, "files": {"episode.json": file_sha256(ep_path)}}
        (pkg / "manifest.json").write_bytes(canonical(manifest))
        return sha256_bytes(canonical(manifest))

    m1 = make_pkg("d1")
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,choice,pause_requested,created_at,updated_at) VALUES('c1',?,'delivery','running','{\"deliveryId\":\"d1\"}',NULL,NULL,0,1,1)", (eid,))
        db.execute("INSERT INTO artifact(id,project_id,episode_id,stage,revision) VALUES('apub',?,?,'publish',1)", (pid, eid))
        db.execute("INSERT INTO version(id,artifact_id,display_no,origin,content,blob_hash,created_at) VALUES('vpub','apub',1,'manual','{}','h1',1)")
        db.execute("UPDATE artifact SET adopted_version_id='vpub' WHERE id='apub'")
        db.execute("INSERT INTO delivery(id,episode_id,scope,segments,manifest_hash,relpath,state,versions,created_at) VALUES('d1',?,'full','[\"SEG01\"]',?,'packages/d1','deliverable','{\"publish\":\"vpub\"}',1)", (eid, m1))
        db.execute("INSERT INTO film_start(episode_id,publish,state,delivery,error) VALUES(?,'vpub','已开工','d1','')", (eid,))
    q = VideoQueue(wb.store.root)
    q.enqueue_batch("d1", [body("SEG01")], whole_episode=True)

    # Direction A: ending frontend continuous run also ends backend video queue and film_start.
    wb.cancel_continuous("c1")
    assert q.view("d1")["ended"] is True
    assert q.view("d1")["jobs"][0]["state"] == "已结束"
    assert q.view("d1")["music"]["state"] == "已结束"
    assert filmauto.resume_delivery(wb, "d1")["state"] == "已结束"

    # Direction B: ending from backend video API also cancels active frontend continuous_run.
    _, eid2 = env.new_episode(code="E02", project_id=pid)
    m2 = make_pkg("d2", "vpub2")
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO continuous_run(id,episode_id,target_stage,state,cursor,reason,choice,pause_requested,created_at,updated_at) VALUES('c2',?,'delivery','paused','{\"deliveryId\":\"d2\"}',NULL,NULL,1,2,2)", (eid2,))
        db.execute("INSERT INTO artifact(id,project_id,episode_id,stage,revision) VALUES('apub2',?,?,'publish',1)", (pid, eid2))
        db.execute("INSERT INTO version(id,artifact_id,display_no,origin,content,blob_hash,created_at) VALUES('vpub2','apub2',1,'manual','{}','h2',2)")
        db.execute("UPDATE artifact SET adopted_version_id='vpub2' WHERE id='apub2'")
        db.execute("INSERT INTO delivery(id,episode_id,scope,segments,manifest_hash,relpath,state,versions,created_at) VALUES('d2',?,'full','[\"SEG01\"]',?,'packages/d2','deliverable','{\"publish\":\"vpub2\"}',2)", (eid2, m2))
        db.execute("INSERT INTO film_start(episode_id,publish,state,delivery,error) VALUES(?,'vpub2','待开工','d2','')", (eid2,))
    q.enqueue_batch("d2", [body("SEG01")], whole_episode=True)

    app = create_app(wb, inline_worker=True, token="tok")
    client = TestClient(app)
    headers = {"x-adw-token": "tok"}
    res = client.post("/api/video/d2/end", headers=headers)
    assert res.status_code == 200
    assert res.json()["ended"] is True
    assert wb._continuous_record("c2")["state"] == "cancelled"
    r_pause = client.post("/api/video/d2/pause/false", headers=headers)
    assert r_pause.status_code == 422 and "已结束" in r_pause.json()["error"]
    r_bgm = client.post("/api/video/d2/bgm/retry", headers=headers)
    assert r_bgm.status_code == 422 and "已结束" in r_bgm.json()["error"]
    assert client.post("/api/video/d2/continue", headers=headers).json()["state"] == "已结束"


def test_filmauto_resumes_after_delivery_succeeds_for_same_publish_in_advanced_mode(tmp_path):
    from helpers import Env
    from workbench import filmauto
    from workbench.db import transaction

    env = Env(tmp_path)
    case = env.full_episode(segments={"G01": [8000]}, deliver=False)
    eid = case["eid"]
    publish = env.art(eid, "publish")["adopted_version_id"]
    queue = VideoQueue(env.wb.store.root)

    # Simulate an earlier failed auto-start before full delivery was ready (delivery=NULL).
    with transaction(env.wb.db_path) as db:
        db.execute(
            "INSERT INTO film_start(episode_id,publish,state,delivery,error) VALUES(?,?,'开工受阻',NULL,'结构阻断：交付核验未通过') "
            "ON CONFLICT(episode_id) DO UPDATE SET publish=excluded.publish,state='开工受阻',delivery=NULL,error=excluded.error",
            (eid, publish),
        )
        db.execute(
            "INSERT INTO film_start_recovery(episode_id,publish,delivery,attempts,retry_at) VALUES(?,?,NULL,1,NULL) "
            "ON CONFLICT(episode_id) DO UPDATE SET publish=excluded.publish,delivery=NULL,attempts=1,retry_at=NULL",
            (eid, publish),
        )

    delivery = env.wb.deliver(eid, "full", "final-deliver")["deliveryId"]
    resumed = filmauto.resume_delivery(env.wb, delivery)
    assert resumed["state"] == "待开工" and resumed["error"] == ""

    filmauto.advance(env.wb, queue)
    with env.db() as db:
        row = db.execute("SELECT state, error, delivery FROM film_start WHERE episode_id=?", (eid,)).fetchone()
    assert tuple(row) == ("已开工", "", delivery)
