"""No network, publisher account, or production files."""
import json

import pytest

from test_social_publisher import bound_env, supply, fixture, status
from test_topic_summaries import card
from workbench import spfeedback
from workbench.errors import Conflict
from workbench.executors.fake import quota_exhausted
from workbench.service import Workbench
from workbench.db import transaction
from helpers import Env


def ideas(text):
    return dict(candidates=[card(n, "独立故事"+n) for n in text])


def execute(wb, turn):
    wb.execute_free_chat(turn["turnId"],turn["attemptId"])


def retry(wb,pid,turn,command="retry"):
    return wb.retry_free_chat(pid,turn["turnId"],turn["attemptId"],command)


@pytest.mark.parametrize("mode",["unbound","empty","withdrawn","weights","no_weight"])
def test_continuation(tmp_path,monkeypatch,mode):
    if mode == "unbound":
        env = Env(tmp_path)
        pid = env.wb.create_project("puggy","隔离")["projectId"]
    else:
        env,pid = bound_env(tmp_path)
        calls,body = supply(monkeypatch,env,pid)
        if mode!="empty":
            if mode=="no_weight":
                body.update(works=[],directions=[])
            spfeedback.sync(env.wb,pid,lambda _:None)
            if mode=="withdrawn":
                with transaction(env.wb.db_path) as db:
                    db.execute("UPDATE sp_feedback_v2 SET invalid_through=1")
    wb = env.wb
    env.codex.script = [lambda req:ideas("甲乙"),quota_exhausted,lambda req:ideas("丙丁戊")]
    first = wb.start_topic_research(pid,"海边","codex","first",candidate_count=5)
    execute(wb,first)
    assert wb.topic_researches(pid)["runs"][0]["completedCount"]==2
    wb = Workbench(wb.store.root,wb.executors)
    second = retry(wb,pid,first)
    with pytest.raises(Conflict):
        retry(wb,pid,first,"other-tab")
    execute(wb,second)
    execute(wb,second)
    run = wb.topic_researches(pid)["runs"][0]
    assert run["status"]=="succeeded",run.get("reason")
    assert [c["title"] for c in run["candidates"]]==list("甲乙丙丁戊")
    assert [req.schema["properties"]["candidates"]["minItems"] for req in env.codex.calls]==[5,3,3]


def test_late_reply_stops_and_reuses_original(tmp_path):
    env,pid = bound_env(tmp_path)
    wb=env.wb
    first=wb.start_topic_research(pid,"海边","codex","start",candidate_count=5)
    def late(req):
        wb.stop_free_chat(pid,first["turnId"],first["attemptId"])
        return ideas("甲乙")
    env.codex.script=[late,lambda req:ideas("丙丁戊")]
    execute(wb,first)
    assert len(env.codex.calls)==1 and wb.topic_researches(pid)["runs"][0]["status"]=="stopped"
    execute(wb,retry(wb,pid,first))
    run = wb.topic_researches(pid)["runs"][0]
    assert [c["title"] for c in run["candidates"]]==list("甲乙丙丁戊")
    assert len(env.codex.calls)==2


def test_unknown_does_not_resubmit(tmp_path):
    from workbench.executors.base import ExecOutcome
    env,pid = bound_env(tmp_path)
    wb=env.wb
    first=wb.start_topic_research(pid,"海边","codex","start",candidate_count=5)
    env.codex.script=[lambda req:ExecOutcome(False,error_class="submission_unknown")]
    execute(wb,first)
    execute(wb,retry(wb,pid,first))
    assert len(env.codex.calls)==1 and wb.topic_researches(pid)["runs"][0]["status"]=="failed"
