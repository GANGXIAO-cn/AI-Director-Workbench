"""Offline queue receipts and synthetic manuscripts only."""
import json

import httpx
import pytest

import test_videochannels as fixtures
from test_videochannels import Network, account, network, prepared, clip
from workbench import falvideo, videochannels, videosegment, videoformats
from workbench.storage import canonical, sha256_bytes


queue = fixtures.queue


def manuscript(size):
    seg, assets, inputs = prepared(5)
    frames = [dict(slot=n, imageHash=assets[str(n)]["sha256"]) for n in range(2, 6)]
    original = """Reference media:
Image 1: Fixed identity and costume. Keep every detail.
Story and camera:
Use the same lens. KEEP
Shots:
[Shot 1] 0–35 s | Continue from Image 2. Image 3, Image 4 and Image 5 show the "VIP" sign.
Sound:
LEO says “保留原文”. Wind.
Music: None"""
    text = videoformats.sync_frames(original, frames)
    seg["prompt"] = text.replace("KEEP", "x" * (size - len(text) + 4))
    assert len(seg["prompt"]) == size
    return (seg, assets, inputs), frames


def test_over_limit_never_uploads(queue, monkeypatch):
    net = Network()
    network(monkeypatch, net)
    source, _ = manuscript(25001)
    with pytest.raises(ValueError, match="25000"):
        videosegment.generate(queue.data, "d", "A", queue.directory("d","A",0),
                              account(queue), workflow="model", prepared=source)
    assert not net.calls


def test_only_generated_declarations_may_shrink():
    source, frames = manuscript(25088)
    original = source[0]["prompt"]
    compact, _ = falvideo.compile_request(*source, videochannels.FAL, bindings=frames)
    assert len(compact["prompt"]) <= 25000
    assert compact["prompt"].split("Story and camera:")[1] == original.split("Story and camera:")[1]
    assert videoformats.sync_frames(compact["prompt"], frames) == original == source[0]["prompt"]


def test_result_error_keeps_cause_without_input():
    def mock(req):
        if req.url.path.endswith("status"):
            return httpx.Response(200, json={"status":"COMPLETED"})
        return httpx.Response(422, json={"detail":[dict(type="string_too_long", loc=["body","prompt"],
            msg="String should have at most 25000 characters", input="private manuscript")]})
    state = dict(binding=dict(site="https://queue.fal.run"), statusUrl="https://queue.fal.run/status",
                 responseUrl="https://queue.fal.run/result")
    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        result = falvideo.FalQueue(client, "secret", state).query("test")
    assert result["code"] == "FAILED" and "25000" in str(result)
    assert "private manuscript" not in str(result)


@pytest.mark.parametrize("size", [24999, 25000])
def test_boundary_is_identical(size):
    source, frames = manuscript(size)
    assert falvideo.compile_request(*source, videochannels.FAL, bindings=frames)[0]["prompt"] == source[0]["prompt"]


def test_smaller_template_and_other_model():
    source, frames = manuscript(25088)
    custom = dict(videochannels.FAL, model="another/endpoint")
    assert falvideo.compile_request(*source, custom, bindings=frames)[0]["prompt"] == source[0]["prompt"]
    source[0]["videoProfile"]["maxChars"] = 24987
    with pytest.raises(ValueError, match="24987"):
        falvideo.compile_request(*source, videochannels.FAL, bindings=frames)


def test_never_shorten_unverified_lines():
    source, frames = manuscript(25088)
    for wrong in ([dict(b, imageHash="stale") for b in frames], []):
        with pytest.raises(ValueError, match="25000"):
            falvideo.compile_request(*source, videochannels.FAL, bindings=wrong)
    source[0]["prompt"] = source[0]["prompt"].replace("for shot 1.", "for shot 1. Keep my exact text.")
    with pytest.raises(ValueError, match="25000"):
        falvideo.compile_request(*source, videochannels.FAL, bindings=frames)


def enqueue(q, monkeypatch):
    from workbench import videoplan
    monkeypatch.setattr(videoplan, "material", lambda *_: ({"A": [],"B":[]},
        lambda _:dict(videoChannel="fal", videoProfile={"format":"happywan"})))
    q.enqueue("d","A",[])
    return q.directory("d","A",0)


def run_job(q, source, monkeypatch):
    monkeypatch.setattr(videosegment, "prepare", lambda *a: (source, []))
    with q.db() as db:
        job = dict(db.execute("SELECT * FROM job WHERE segment='A'").fetchone())
    q.execute(dict(job, state="生成中", workflow="model"), account(q), [], {})


class Invalid(Network):
    def __init__(self, where):
        super().__init__()
        self.where = where

    def __call__(self, req):
        detail = dict(type="string_too_long", loc=["body","prompt"],
                      msg="String should have at most 25000 characters", input="private manuscript")
        if self.where == "submit" and req.url.host == "queue.fal.run" and req.method == "POST":
            self.body.append(json.loads(req.content))
            return httpx.Response(400, json=dict(detail=[detail]))
        if self.where == "result" and req.url.path == "/accepted":
            return httpx.Response(422, json=dict(detail=[detail]))
        if self.where == "status" and req.url.path == "/accepted/status":
            return httpx.Response(200, json=dict(status="FAILED",error=detail))
        return super().__call__(req)


@pytest.mark.parametrize("where", ["submit", "result", "status"])
def test_no_replay_for_invalid_parameters(queue, monkeypatch, where):
    out = enqueue(queue, monkeypatch)
    net = Invalid(where)
    network(monkeypatch, net)
    source = prepared(1)
    run_job(queue, source, monkeypatch)
    item = queue.view("d")["jobs"][0]
    assert item["state"] == "需处理" and "25000" in item["error"]
    assert "private manuscript" not in item["error"] and "simulated-a" not in item["error"]
    assert len(net.body) == 1 and not (out/"failed-submission.json").exists()
    queue.dispatch()
    assert len(net.body) == 1
    queue.retry("d","A")
    run_job(queue, source, monkeypatch)
    assert len(net.body) == 1 and "未重复提交" in queue.view("d")["jobs"][0]["error"]


def test_old_failure_can_queue_while_paused_same_round(queue, monkeypatch):
    out = enqueue(queue, monkeypatch)
    out.mkdir(parents=True, exist_ok=True)
    source, frames = manuscript(25088)
    seg, assets, _ = source
    old = dict(status="cloud_failed", code="FAILED", error={}, task="old2", prompt=seg["prompt"],
               references=dict(image=[a["sha256"] for a in assets.values()]),
               binding=dict(protocol="fal-queue", model=videochannels.FAL["model"], site=videochannels.FAL["site"],
                            inputHash=sha256_bytes(canonical([seg,assets]))))
    (out/"bindings.json").write_bytes(canonical(dict(bindings=frames)))
    (out/"failed-submission.json").write_bytes(canonical(dict(old, task="old1")))
    (out/"trial.json").write_bytes(canonical(old))
    with queue.db() as db:
        db.execute("UPDATE job SET state='需处理',error='查询返回 FAILED {}' WHERE segment='A'")
    queue.pause("d",True)
    item = queue.view("d")["jobs"][0]
    assert item["canResubmitVideo"] and "25088" in item["error"] and "超出 88" in item["error"]
    net = Network()
    net.phases = ["FAILED"]
    network(monkeypatch, net)
    queue.retry("d","A")
    with pytest.raises(ValueError):
        queue.retry("d","A")
    queue.dispatch()
    assert not net.calls and queue.view("d")["paused"]
    assert queue.view("d")["jobs"][0]["state"] == "排队中"
    assert {json.loads(p.read_bytes())["task"] for p in out.glob("failed-submission*.json")} == {"old1","old2"}
    queue.pause("d",False)
    run_job(queue, source, monkeypatch)
    assert len(net.body) == 1
    saved = json.loads((out/"trial.json").read_bytes())
    assert saved["prompt"] == net.body[0]["prompt"] and len(saved["prompt"]) == 24988
    assert videoformats.sync_frames(saved["prompt"],frames) == old["prompt"]
    assert saved["references"]["image"] == old["references"]["image"]
    assert queue.view("d")["jobs"][0]["round"] == 0


def test_paused_failed_round_through_adoption_once(queue, monkeypatch):
    from workbench.videoqueue import VideoQueue
    out = enqueue(queue, monkeypatch)
    out.mkdir(parents=True, exist_ok=True)
    source, frames = manuscript(25088)
    seg, assets, _ = source
    old = dict(status="cloud_failed", task="failed", code="FAILED", prompt=seg["prompt"],
               binding=dict(protocol="fal-queue", model=videochannels.FAL["model"], site=videochannels.FAL["site"],
                            inputHash=sha256_bytes(canonical([seg,assets]))))
    (out/"bindings.json").write_bytes(canonical(dict(bindings=frames)))
    (out/"trial.json").write_bytes(canonical(old))
    with queue.db() as db:
        db.execute("UPDATE job SET state='需处理' WHERE segment='A'")
    queue.pause("d", True)
    queue.retry("d", "A")
    net = Network(clip(queue.data/"sample.mp4",35))
    network(monkeypatch, net)
    monkeypatch.setattr(videosegment, "prepare", lambda *a: (source, []))
    monkeypatch.setattr(videosegment, "review", lambda *a: dict(visualReview=dict(decision="采用")))
    q = VideoQueue(queue.data)
    q.dispatch()
    assert not net.calls
    q.pause("d", False)
    for _ in range(2):
        q.dispatch()
        for worker in list(q.running.values()):
            worker.join(timeout=10)
    job = q.view("d")["jobs"][0]
    assert job["state"] == "已采用", job["error"]
    assert len(net.body) == 1 and len(net.body[0]["prompt"]) == 24988
    assert len(net.uploads) == 5 and job["round"] == 0
    assert (out/"result.mp4").read_bytes() == net.payload
    assert json.loads((out/"failed-submission.json").read_bytes()) == old


def test_long_segment_all_23_action_references_kept_with_16_images():
    source = prepared(16)
    seg, assets, _ = source
    targets = {13:[1,2,3,4], 14:[7,9], 15:[6,7,9,10,12], 16:[8,9,*range(10,20)]}
    frames = [dict(slot=n, imageHash=assets[str(n)]["sha256"]) for n in targets]
    lines = ["Reference media:"] + [f"Image {n}: approved original, preserve." for n in range(1,13)]
    lines += ["Story and camera:", "Original story.", "Shots:"]
    for shot in range(1,20):
        refs = "".join(f"Continue from Image {n}. " for n, shots in targets.items() if shot in shots)
        lines.append(f'[Shot {shot}] {shot-1}–{shot} s | {refs}The "VIP" sign is in frame.')
    lines += ["Sound:", 'LEO says “开门”.', "Music: None"]
    original = videoformats.sync_frames("\n".join(lines), frames)
    seg["prompt"] = original.replace("Original story.", "Original story."+"a"*(25088-len(original)))
    body,groups = falvideo.compile_request(*source, videochannels.FAL, bindings=frames)
    assert len(body["prompt"]) == 24988 and body["prompt"].count("Continue from Image ") == 23
    assert videoformats.sync_frames(body["prompt"],frames) == seg["prompt"]
    assert [a["id"] for a in groups["image"]] == [str(i) for i in range(1,17)]
    assert body["prompt"].split("Story and camera:")[1] == seg["prompt"].split("Story and camera:")[1]


def test_error_redaction_and_transient_classification():
    info = falvideo._failure_info({"detail":[{"msg":"bad secret-key at https://private.invalid/key user-body",
       "input":"user-body", "loc":["body","prompt"]}]},422,"secret-key")
    assert info["parameterError"] and "body.prompt" in info["message"]
    assert not any(s in info["message"] for s in ["private.invalid","secret-key","user-body"])
    assert falvideo._failure_info({"error_type":"validation_error"},200,"test")["parameterError"]
    assert not falvideo._failure_info({"error":"worker failed"},200,"test")["parameterError"]


def test_transient_cloud_failure_still_retries_once(queue, monkeypatch):
    out = enqueue(queue,monkeypatch)
    net = Network()
    net.phases = ["FAILED"]
    network(monkeypatch,net)
    source = prepared(1)
    run_job(queue,source,monkeypatch)
    assert queue.view("d")["jobs"][0]["state"] == "排队中"
    assert json.loads((out/"trial.json").read_bytes())["status"] == "retry_ready"
    run_job(queue,source,monkeypatch)
    assert queue.view("d")["jobs"][0]["state"] == "需处理"
    assert len(net.body) == 2
