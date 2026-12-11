"""T33 exercises a single background request through a model change and a local write fault."""
import json

import httpx

from helpers import Env
from test_chat_api_receipts import load_receipt, mock_transport
from test_continuous_wake import run_record
from test_responses_api import response
from workbench.executors import responses_api
from workbench.executors.fake import STORY, draft


def test_inflight_switch_retrieves_original_then_reuses_reply_before_new_work(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_ENV_FILE", str(tmp_path / "test.env"))
    monkeypatch.setattr(responses_api, "sleep", lambda _: None)
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.save_provider("隔离回执测试", "https://api.openai.com/v1", "bearer")["id"]
    wb.set_provider_key(pid, 1, "fixture-secret")
    provider = "api:" + pid
    old_model = "gpt-6.2-sol"
    _, eid = env.new_episode(plan={"create": {"provider": provider, "model": old_model},
                                   "review": {"provider": "antigravity"}})
    aid = env.art(eid, "story")["id"]
    cid = run_record(env, eid)
    rid = wb.create_task(eid, "story", "起草故事")["runId"]
    wb._continuous_cursor(cid, queue=[rid], ownedRuns=[rid], runId=rid)
    receipt_path = wb.store.run_dir(rid) / "work/api-dispatch-1.json"
    original_story = dict(STORY, title="值夜班的第一张交接单")
    sent = []

    def handle(request):
        sent.append((request.method, request.url.path))
        if request.method == "POST":
            assert json.loads(request.content)["model"] == old_model
            return httpx.Response(200, json={"id": "resp_test", "status": "queued"})
        if len(sent) == 2:
            pending = load_receipt(receipt_path)
            assert (pending["state"], pending["responseId"]) == ("submitted", "resp_test")
            wb.save_stage_executor(aid, "create", "codex", "new-writer")
            raise httpx.ReadError("first receipt lookup disconnected", request=request)
        changes = [{"field": key, "value": value} for key, value in original_story.items()]
        return httpx.Response(200, json=response(text=json.dumps({"changes": changes})))

    mock_transport(monkeypatch, handle)
    ingest = wb._ingest
    writes = []

    def fail_once(run_id, kind, outcome, *args, **kwargs):
        writes.append((run_id, kind, load_receipt(receipt_path)["state"], outcome.structured))
        if len(writes) == 1:
            raise RuntimeError("temporary local write failure")
        return ingest(run_id, kind, outcome, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(wb, "_ingest", fail_once)
        wb._continuous_execute(cid)

    expected = [("POST", "/v1/responses"), ("GET", "/v1/responses/resp_test"),
                ("GET", "/v1/responses/resp_test")]
    assert sent == expected
    receipt = load_receipt(receipt_path)
    assert receipt["recovered"] and receipt["retrievalCount"] == 2
    assert len(writes) == 2 and writes[0] == writes[1] and writes[0][:3] == (rid, "draft", "returned")
    assert not wb._continuous_record(cid)["cursor"]["queue"]
    assert not env.codex.calls and not env.ag.calls and not env.claude.calls
    first, = env.art(eid, "story")["versions"]
    assert first["content"]["title"] == original_story["title"]
    with env.db() as db:
        run, = db.execute("SELECT id, status, provider, requested_model, format_attempts FROM run")
        assert tuple(run) == (rid, "succeeded", provider, old_model, 0)
        assert db.execute("SELECT count(*) FROM version WHERE source_run_id=?", (rid,)).fetchone()[0] == 1

    env.codex.script = [lambda req: draft(req, title="交接单上的爪印")]
    fresh = wb.create_task(eid, "story", "只修改标题", base_version_id=first["id"])["runId"]
    env.drain(fresh)
    assert [(req.run_id, req.model) for req in env.codex.calls] == [(fresh, "new-writer")]
    assert sent == expected and not env.ag.calls and not env.claude.calls
    first_again, revised = env.art(eid, "story")["versions"]
    assert first_again["id"] == first["id"] and first_again["content"] == first["content"]
    assert revised["content"] == dict(first["content"], title="交接单上的爪印")
