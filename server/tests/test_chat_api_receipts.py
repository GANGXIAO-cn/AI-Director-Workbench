"""Verify chat API receipts with local in-memory transports."""
import json
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import Env
from workbench.app import create_app
from workbench.executors import chat_api
from workbench.executors.base import ExecRequest


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_ENV_FILE", str(tmp_path / "test.env"))
    wb = Env(tmp_path).wb
    pid = wb.save_provider("模拟模型服务", "https://example.invalid/v1", "bearer")["id"]
    wb.set_provider_key(pid, 1, "fixture-secret-key-for-receipts")
    return wb, wb.executors["api:" + pid]


def mock_transport(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))


def load_receipt(path):
    return json.loads(path.read_bytes())


def test_topic_api_records_headers_and_body_separately(tmp_path, monkeypatch, api):
    wb, executor = api
    project = wb.create_project("_template", "隔离选题验证")["projectId"]
    tasks = [wb.start_topic_research(project, "离线选题要求", executor.name, f"research-{i}",
                                     candidate_count=3, model="fixture-model", effort="high") for i in range(2)]
    cards = [dict(title=f"选题 {i}", premise=f"不同的故事 {i}", mechanism="事件发展", motivation="角色动机",
                  difference="题材差异", reference_id="R1",
                  runtime={"form": "短篇", "minSeconds": 70, "maxSeconds": 80}) for i in range(3)]
    usage = dict(prompt_tokens=100, completion_tokens=80, total_tokens=180,
                 prompt_tokens_details=dict(cached_tokens=40),
                 completion_tokens_details=dict(reasoning_tokens=50))
    reply = json.dumps({"choices": [{"message": {"content": json.dumps({"candidates": cards})}}],
                        "usage":usage, "service_tier":"default", "model":"fixture-model"}).encode()
    receipts = [wb.store.run_dir(task["attemptId"]) / "work" / "api-dispatch-1.json" for task in tasks]
    clock = [10.0]
    sent_ids = []
    monkeypatch.setattr(chat_api, "monotonic", lambda: clock[0])

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            pending = load_receipt(receipts[len(sent_ids) - 1])
            assert pending["state"] == "submitted"
            assert pending["requestId"] == "req-fixture"
            assert pending["responseHeadersMs"] == 250
            assert "responseCompleteMs" not in pending
            clock[0] += 0.75
            yield reply

    def handle(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-secret-key-for-receipts"
        payload = json.loads(request.content)
        assert payload["reasoning_effort"] == "high" and payload["stream"] is False
        assert "stream_options" not in payload
        sent_id = request.headers["x-client-request-id"]
        assert UUID(sent_id).version == 4
        assert load_receipt(receipts[len(sent_ids)])["clientRequestId"] == sent_id
        sent_ids.append(sent_id)
        clock[0] += 0.25
        return httpx.Response(200, stream=Body(), headers={"x-request-id": "req-fixture"})

    mock_transport(monkeypatch, handle)
    for task in tasks:
        wb.execute_free_chat(task["turnId"], task["attemptId"])
    assert len(set(sent_ids)) == 2
    assert all(len(run["candidates"]) == 3 for run in wb.topic_researches(project)["runs"])
    for receipt, sent_id in zip(receipts, sent_ids):
        row = load_receipt(receipt)
        assert row["state"] == "returned"
        assert row["clientRequestId"] == sent_id
        assert row["responseCompleteMs"] == 1000
        assert row["totalMs"] == 1000 and row["usage"] == usage
        assert "firstTextMs" not in row  # Non-streaming fallback has no observed first text event.
        assert "fixture-secret-key" not in receipt.read_text()
        assert "离线选题要求" not in receipt.read_text()

    client = TestClient(create_app(wb, inline_worker=True))
    response = client.get("/api/q/activity_log", params={"args": json.dumps({"project_id": project})})
    assert response.status_code == 200
    expected = {r["clientRequestId"]: r for item in response.json()["items"] for r in item["apiReceipts"]}
    assert set(expected) == set(sent_ids)
    assert all(r["requestId"] == "req-fixture" and r["responseCompleteMs"] == 1000 for r in expected.values())
    assert all(r["usage"] == usage and r["totalMs"] == 1000 and r["serviceTier"] == "default"
               and r["effort"] == "high" and r["startedAt"] > 0 for r in expected.values())
    assert "fixture-secret-key" not in response.text and "离线选题要求" not in response.text


@pytest.mark.parametrize(("error", "phase", "known_not_sent"), [
    (httpx.PoolTimeout, "connection_pool", True),
    (httpx.ConnectTimeout, "connect", True),
    (httpx.WriteTimeout, "send_request", False),
    (httpx.ReadTimeout, "response_headers", False),
    (httpx.ReadTimeout, "response_body", False),
])
def test_api_receipt_records_timeout_phase(tmp_path, monkeypatch, api, error, phase, known_not_sent):
    _, executor = api
    work = tmp_path / "work"
    marker = work / "api-dispatch-1.json"
    clock = [5.0]
    sent_ids = []
    monkeypatch.setattr(chat_api, "monotonic", lambda: clock[0])

    class PartialBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"choices":'
            clock[0] += 2
            raise error("raw transport diagnostic")

    def handle(request):
        sent_ids.append(request.headers["x-client-request-id"])
        clock[0] += 0.5
        if phase == "response_body":
            return httpx.Response(200, stream=PartialBody(), headers={"x-request-id": "req-partial"})
        raise error("raw transport diagnostic", request=request)

    mock_transport(monkeypatch, handle)
    request = ExecRequest("offline", "create", "draft", "本地模拟", None, "new", work, model="fixture-model")
    outcome = executor.start(request)
    receipt = load_receipt(marker)
    assert not outcome.ok and outcome.error_class == ("network" if known_not_sent else "submission_unknown")
    assert receipt["clientRequestId"] == sent_ids[0]
    assert receipt["timeoutPhase"] == phase
    assert receipt["transportError"] == error.__name__
    assert receipt["elapsedMs"] == (2500 if phase == "response_body" else 500)
    assert "responseCompleteMs" not in receipt and "raw transport diagnostic" not in marker.read_text()
    if phase == "response_body":
        assert (receipt["status"], receipt["requestId"], receipt["responseHeadersMs"]) == (200, "req-partial", 500)
    else:
        assert "responseHeadersMs" not in receipt
    assert receipt["state"] == ("not_sent" if known_not_sent else "submitted")
    assert chat_api.unresolved_dispatch(work) == (None if known_not_sent else receipt)
    if not known_not_sent:
        assert executor.start(request).error_class == "submission_unknown"
        assert len(sent_ids) == 1 and load_receipt(marker) == receipt


def test_usage_ignores_unreported_or_invalid_counts():
    receipt = {}
    chat_api.record_usage(receipt, {"usage": {"prompt_tokens":12, "completion_tokens":True,
        "prompt_tokens_details":{"cached_tokens":0, "cache_write_tokens":-1, "private":"secret"},
        "completion_tokens_details":{"reasoning_tokens":None}}})
    assert receipt == {"usage":{"prompt_tokens":12,"prompt_tokens_details":{"cached_tokens":0}}}


def test_shared_jpeg_keeps_its_mime_type_and_bytes(tmp_path, monkeypatch, api):
    import base64
    from io import BytesIO
    from PIL import Image
    from workbench.requestimages import RequestImage, executor_images
    wb, executor = api
    out = BytesIO()
    Image.new("RGB", (4,4)).save(out, "JPEG")
    raw = out.getvalue()
    entry = dict(role="image", name="附件.jpg", sha256=wb.store.put_blob(raw))
    work = tmp_path/"work"
    work.mkdir()
    req = ExecRequest("fixture","review","review","离线",None,"ephemeral",work,
                      model="fixture-model",images=[RequestImage.original(entry, entry["name"])])
    sent = []
    def handle(request):
        sent.append(json.loads(request.content)["messages"][0]["content"][1]["image_url"]["url"])
        return httpx.Response(200,json={"choices":[{"message":{"content":'{"reply":"ok"}'}}]})
    mock_transport(monkeypatch, handle)
    executor.start(executor_images(wb.store, executor, req))
    assert sent == ["data:image/jpeg;base64," + base64.b64encode(raw).decode()]
    assert not (wb.store.root/"image-cache"/"names").exists()
