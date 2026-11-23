"""Verify the actual model boundary, cache reuse and failure recovery offline."""
import json
import sqlite3

import httpx
import pytest

from helpers import Env
from workbench import topicsummary
from workbench.executors.fake import quota_exhausted


DETAIL = "MILO在车站归还错拿的箱子。" + "箱子底有三枚铜钉，沿墙绕过两排长椅。" * 25
SUMMARY = "MILO误拿别人的行李，为赶在发车前归还，追着失主穿过车站，却发现对方也拿了自己的箱子，最终互换。"


def card(title="新故事", premise="MILO在车站用箱子搭建临时舞台，表演筹款修复时钟，最后与乘客一起等到准点列车。"):
    return dict(title=title, premise=premise, mechanism="共同完成表演", motivation="修好时钟",
                difference="同在车站使用箱子，但目标、主要行动及结果不同，不重复。", reference_id="R1",
                summary="MILO组织乘客表演筹款修复车站时钟，最终恢复准点发车。",
                runtime=dict(form="短篇", minSeconds=60, maxSeconds=90))


def run(wb, pid, command, provider="codex", model=None, count=1):
    turn = wb.start_topic_research(pid, "车站里的故事", provider, command, candidate_count=count, model=model)
    wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    result = wb.topic_researches(pid)["runs"][0]
    return turn, result


@pytest.mark.parametrize("provider", ["codex", "antigravity", "api"])
def test_transports_only_send_summaries_and_reuse_cache(tmp_path, monkeypatch, provider):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    tid = wb.add_topic(pid, "旧01", DETAIL)["topicId"]
    sent = []

    def respond(purpose, prompt):
        sent.append((purpose, prompt))
        if purpose == "topic_summary":
            assert DETAIL in prompt and "不要逐个保留关键事件" in prompt
            return {"summaries": {"s0": SUMMARY}}
        assert DETAIL not in prompt and "铜钉" not in prompt
        assert SUMMARY in prompt and "正式候选 · 旧01" in prompt
        assert "题材、道具、场景、个别桥段相同" in prompt
        assert "旧题仅依据查重摘要比较核心创意与主要情节走向" in prompt
        assert "summary_source" not in prompt
        return {"candidates": [card()]}

    if provider == "api":
        ident = wb.save_provider("摘要测试", "http://localhost/v1", "local")["id"]
        with env.db() as db:
            db.execute("UPDATE api_provider SET models=? WHERE id=?", ('["test-model"]', ident))
        provider = "api:" + ident
        client = httpx.Client
        def handle(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][0]["content"]
            purpose = "topic_summary" if "===== summary_source" in prompt else "topic_research"
            assert payload["model"] == "test-model"
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps(respond(purpose, prompt), ensure_ascii=False)}}]})
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))
        model = "test-model"
    else:
        executor = wb.executors[provider]
        executor.script = [lambda req: respond(req.purpose, req.prompt) for _ in range(5)]
        model = None
    first, result = run(wb, pid, "first", provider, model)
    assert result["status"] == "succeeded", result["reason"]
    _, result = run(wb, pid, "second", provider, model)
    assert result["status"] == "succeeded", result["reason"]
    assert [p for p, _ in sent] == ["topic_summary", "topic_research", "topic_research"]
    with env.db() as db:
        assert db.execute("SELECT summary FROM topic_summary WHERE project_id=?", (pid,)).fetchone()[0] == SUMMARY
        db.execute("UPDATE topic SET mechanism=? WHERE id=?", ("行李被卖掉，重新筹钱赎回", tid))
    _, result = run(wb, pid, "changed", provider, model)
    assert result["status"] == "succeeded", result["reason"]
    # Summaries are write-once, even if an old record were edited outside the UI.
    assert [p for p, _ in sent].count("topic_summary") == 1


def test_new_cards_save_summary_and_survive_restart_and_supplement(tmp_path):
    from workbench.service import Workbench
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    original = card(premise=DETAIL)
    env.codex.script = [lambda req: {"candidates": [original]}]
    turn, result = run(wb, pid, "new")
    assert result["status"] == "succeeded"
    wb.accept_research_topic(pid, turn["turnId"], 0, "新01", "save")
    wb = Workbench(wb.store.root, wb.executors)
    env.codex.script = [lambda req: {"candidates": [card()]},
                        lambda req: {"candidates": [card("另一题", "MILO在车站揭穿冒牌检票员，帮助乘客找回车票。")]}]
    _, result = run(wb, pid, "supplement", count=2)
    assert result["status"] == "succeeded", result["reason"]
    assert len(result["candidates"]) == 2
    for request in env.codex.calls[1:]:
        assert request.purpose == "topic_research"
        assert DETAIL not in request.prompt and original["summary"] in request.prompt


def test_partial_summary_failure_reuses_completed_batches_on_retry(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    for n in range(9):
        wb.add_topic(pid, f"旧{n:02d}", DETAIL + str(n))
    env.codex.script = [lambda req: {"summaries": {f"s{i}": SUMMARY + str(i) for i in range(8)}}, quota_exhausted]
    turn, result = run(wb, pid, "partial")
    assert result["status"] == "waiting_quota"
    assert all(req.purpose == "topic_summary" for req in env.codex.calls)
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM topic_summary").fetchone()[0] == 8
    env.codex.script = [lambda req: {"summaries": {"s0": SUMMARY + "8"}}, lambda req: {"candidates": [card()]}]
    retry = wb.retry_free_chat(pid, turn["turnId"], turn["attemptId"], "retry")
    wb.execute_free_chat(retry["turnId"], retry["attemptId"])
    assert wb.topic_researches(pid)["runs"][0]["status"] == "succeeded"
    last_summary = env.codex.calls[-2]
    assert len(last_summary.schema["properties"]["summaries"]["properties"]) == 1
    assert DETAIL not in env.codex.calls[-1].prompt


@pytest.mark.parametrize("bad", [{"summaries": {}}, {"summaries": {"s0": " "}}, {"summaries": {"s0": "长" * 261}}])
def test_bad_summary_never_falls_back_to_full_history(tmp_path, bad):
    env = Env(tmp_path)
    pid = env.wb.create_project("_template")["projectId"]
    env.wb.add_topic(pid, "旧01", DETAIL)
    env.codex.script = [lambda req: bad]
    _, result = run(env.wb, pid, "bad")
    assert result["status"] == "failed"
    assert len(env.codex.calls) == 1 and env.codex.calls[0].purpose == "topic_summary"
    with env.db() as db:
        assert db.execute("SELECT count(*) FROM topic_summary").fetchone()[0] == 0


def test_short_record_reused_without_call_and_exact_match_still_filtered(tmp_path):
    from workbench.topicresearch import distinct_cards
    env = Env(tmp_path)
    pid = env.wb.create_project("_template")["projectId"]
    env.wb.add_topic(pid, "旧01", SUMMARY)
    _, result = run(env.wb, pid, "short")
    assert result["status"] == "succeeded"
    assert [r.purpose for r in env.codex.calls] == ["topic_research"]
    old = card(premise=SUMMARY)
    different = card("不同故事")
    assert distinct_cards([old, different], [SUMMARY]) == [different]


def test_scope_excludes_parked_discarded_and_unfilmed_deliveries_even_after_queue(tmp_path):
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    kept = wb.add_topic(pid, "想拍", "要保留的车站故事")["topicId"]
    ids = {name:wb.add_topic(pid, name, "车站" + name + DETAIL)["topicId"]
           for name in ("搁置", "弃用", "已交付未拍", "已发布后弃用")}
    wb.set_topic_intent(ids["搁置"], "搁置")
    wb.set_topic_intent(ids["弃用"], "想拍")
    wb.drop_topic(ids["弃用"])
    wb.set_topic_intent(ids["已发布后弃用"], "弃用")
    with env.db() as db:
        db.execute("UPDATE topic SET status='已制作' WHERE id=?", (ids["已交付未拍"],))
        db.execute("INSERT INTO topic_publication VALUES(?,?,?,?,?,?)",
                   (ids["已发布后弃用"], "test", "post", "旧片", "2026-01-01", "record"))
    later = wb.add_topic(pid, "排队后搁置", DETAIL)["topicId"]
    turn = wb.start_topic_research(pid, "车站新题", "codex", "queued", candidate_count=1)
    wb.set_topic_intent(later, "搁置")
    wb.execute_free_chat(turn["turnId"], turn["attemptId"])
    prompt = env.codex.calls[-1].prompt
    assert "要保留的车站故事" in prompt
    assert all("车站" + name not in prompt and " · " + name + " =====" not in prompt for name in ids)
    assert "排队后搁置" not in prompt
    assert all(r.purpose == "topic_research" for r in env.codex.calls)
    with env.db() as db:
        assert [t['id'] for t in topicsummary.comparison_topics(db, pid)] == [kept]
        assert [r[0] for r in db.execute("SELECT topic_code FROM topic_summary")] == ["想拍"]
    assert all(t['code'] == "想拍" for t in wb.similar_topics(pid, "车站"))


def test_direction_writer_and_expert_use_cached_summary(tmp_path):
    from workbench.executors.fake import directed
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    wb.add_topic(pid, "旧01", DETAIL)
    with env.db() as db:
        topicsummary.save(db, pid, "旧01", SUMMARY)
    captured = []
    def response(req):
        if "direction_context" in req.prompt:
            captured.append(req.prompt)
            assert DETAIL not in req.prompt and "铜钉" not in req.prompt
            assert SUMMARY in req.prompt
        assert req.purpose != "topic_summary"
        return directed(req, "codex")
    env.codex.script = [response for _ in range(5)]
    prepared = wb.quick_start_prepare(pid, "MILO在车站归还错拿的箱子", "quick")
    wb._continuous_kickoff(prepared["continuousId"])
    wb._continuous_direction(prepared["continuousId"])
    assert len(captured) == 2


def test_backfill_is_additive_and_summaries_export_with_project(tmp_path):
    import importlib.util
    from pathlib import Path
    from workbench.service import Workbench
    script = Path(__file__).parents[1] / 'scripts' / 'backfill_topic_summaries.py'
    spec = importlib.util.spec_from_file_location('backfill', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = Env(tmp_path)
    wb = env.wb
    pid = wb.create_project("_template")["projectId"]
    wb.add_topic(pid, "旧01", DETAIL)
    ignored = wb.add_topic(pid, "忽略", DETAIL)["topicId"]
    wb.set_topic_intent(ignored, "搁置")
    with env.db() as db:
        before = [tuple(t) for t in db.execute("SELECT * FROM topic ORDER BY id")]
    result = module.backfill(wb.store.root, pid, {"旧01": SUMMARY}, apply=True)
    assert result['prepared'] == result['eligible'] == 1
    result = module.backfill(wb.store.root, pid, {"旧01": "不会覆盖"}, apply=True)
    assert result['prepared'] == 0
    with env.db() as db:
        assert before == [tuple(t) for t in db.execute("SELECT * FROM topic ORDER BY id")]
        assert db.execute("SELECT summary FROM topic_summary").fetchone()[0] == SUMMARY
    folder = tmp_path / 'export'
    wb.export_project_folder(pid, str(folder))
    copy = Workbench(folder, {})
    with sqlite3.connect(copy.db_path) as db:
        assert db.execute("SELECT topic_code,summary FROM topic_summary").fetchall() == [("旧01", SUMMARY)]
