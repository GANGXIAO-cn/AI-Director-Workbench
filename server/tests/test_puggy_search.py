"""No model invocation. Verify public requests, tool receipts, and round ownership."""
from datetime import date, datetime
from types import SimpleNamespace
import json

import httpx
import pytest

from helpers import Env
from test_puggy_round import execute, ideas, retry
from workbench import topicsearch as search
from workbench.executors import cli
from workbench.executors.base import ExecOutcome, ExecRequest
from workbench.executors.fake import quota_exhausted

URL = "https://example.org/day"
LINK = dict(url=URL, title="Public page")
EVENT = dict(type="web_search", id="search1", action=dict(type="search", query="USA"), results=[LINK])


def report():
    return f"话题|街角乐队|{datetime.now(search.EASTERN).date()}|-|广场演奏|人气未知|{URL}"


def request(tmp_path,model):
    folder=tmp_path/"work"
    folder.mkdir()
    return ExecRequest("round","topic_search","topic_search",search.prompt(date.today(),model in search.GOOGLE),
                       None,"ephemeral",folder,model=model,connection=dict(binding="test",proxy="off"))


@pytest.mark.parametrize("model",sorted(search.CODEX))
def test_codex_restricted_search(tmp_path,monkeypatch,model):
    assert search.channel("codex",model)=="codex"
    runner=cli.CodexExecutor()
    monkeypatch.setattr(runner,"binary",lambda:tmp_path/"simulated")
    monkeypatch.setenv("CODEX_HOME",str(tmp_path/"offline"))
    def invoke(args,cwd,stdin,*a,**kw):
        for capability in ("shell_tool","apps","plugins","multi_agent","memories","skill_search"):
            assert args[args.index(capability)-1]=="--disable"
        assert '--ignore-user-config' in args and '--ignore-rules' in args and '--ephemeral' in args
        assert 'web_search="live"' in args and not list(cwd.iterdir())
        assert args[args.index('--model')+1]==model and args[args.index('--sandbox')+1]=="read-only"
        events=[dict(type="item.completed",item=EVENT),
                dict(type="item.completed",item=dict(type="agent_message",text=report())),
                dict(type="turn.completed")]
        return 0,"\n".join(map(json.dumps,events)),""
    monkeypatch.setattr(cli,"invoke",invoke)
    out=runner.start(request(tmp_path,model))
    assert out.ok and out.events==[EVENT]
    parsed=search.parse("codex",dict(text=out.text,events=out.events))
    assert parsed["events"]==["search1"] and parsed["links"]==[LINK]


@pytest.mark.parametrize("model",sorted(search.AGY))
@pytest.mark.parametrize("online",[True,False])
def test_agy_separates_public_search_from_private_ideation(tmp_path,monkeypatch,model,online):
    from test_social_publisher import bound_env, supply
    from workbench import spfeedback
    env,pid=bound_env(tmp_path)
    wb=env.wb
    wb.add_topic(pid,"旧01","旧题私有故事")
    calls,_=supply(monkeypatch,env,pid)
    spfeedback.sync(wb,pid,lambda _:None)
    grounded = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQexample_1="
    event = dict(EVENT,status="completed",results=[])
    def search_reply(req):
        return ExecOutcome(True,text=report().replace(URL,grounded),events=[event],session_id="public-only")
    def draft(req):
        result=ideas("甲")
        result["candidates"][0]["feedback_use"]=dict(sources=["F1"],reason="借用旧故事的目标")
        if online:
            result["candidates"][0]["hotspot_use"]=dict(sources=["H1"],reason="借用场景")
        return result
    env.ag.script=([search_reply] if online else [])+[draft]
    assert search.channel("antigravity",model)=="antigravity"
    options={} if online else dict(online=False)
    execute(wb,wb.start_topic_research(pid,"导演私有要求","antigravity","story",model=model,candidate_count=1,**options))
    run=wb.topic_researches(pid)["runs"][0]
    assert run["status"]=="succeeded",run.get("reason")
    assert run["search"]["state"]==("ready" if online else "off")
    assert [req.purpose for req in env.ag.calls]==(["topic_search"] if online else [])+["topic_research"]
    assert not env.codex.calls and not env.claude.calls and calls==["/status","/versions/1"]
    private=("导演私有要求","旧题私有故事","隔离日常","W001","paired-release-1")
    draft_req=env.ag.calls[-1]
    assert all(s in draft_req.prompt for s in private)
    assert ("街角乐队" in draft_req.prompt)==online
    ref,=run["candidates"][0]["feedbackUse"]["sources"]
    assert (ref["work_uid"],ref["weight"],ref["scope"],ref["window"],ref["version"])==("W001",70,"facebook","D1",1)
    if online:
        first=env.ag.calls[0]
        assert first.model==draft_req.model==model and first.session_mode=="ephemeral"
        assert not first.images and not first.videos and not first.schema
        assert all(s not in first.prompt for s in (*private,pid,str(tmp_path)))
        assert grounded not in draft_req.prompt
        assert run["search"]["items"][0]["url"]==grounded
        assert run["candidates"][0]["hotspotUse"]["sources"]==["H1"]


def test_agy_accepts_only_completed_search_events():
    from io import StringIO
    from workbench.executors.agy_media import media_turn
    def update(**kw):
        return dict(method="session/update",params=dict(update=kw))
    messages=[dict(id=1,result={"agentCapabilities":{}}),dict(id=2,result={"sessionId":"example"})]
    for ident,name,status in (("one","search_web","completed"),("two","search_web","failed"),
                              ("three","grep_search","completed")):
        messages.append(update(sessionUpdate="tool_call",toolCallId=ident,name=name,kind="search",
                               rawInput=dict(query="public query"),status="in_progress"))
        messages.append(update(sessionUpdate="tool_call_update",toolCallId=ident,status=status))
    messages.append(update(sessionUpdate="agent_message_chunk",content=dict(type="text",text="answer")))
    messages.append(dict(id=3,result={"stopReason":"end_turn"}))
    proc=SimpleNamespace(stdin=StringIO(),stdout=StringIO(chr(10).join(map(json.dumps,messages))))
    result=media_turn(proc,dict(images=[],prompt="public query",publicSearch=True))
    assert [e["id"] for e in result["searchEvents"]]==["one"]
    assert result["searchEvents"][0]["action"]["query"]=="public query"
    assert not search.parse("antigravity",dict(text=report(),events=[]))["events"]


def test_agy_reuses_search_when_continuing(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    pid=wb.create_project("puggy","隔离")["projectId"]
    env.ag.script=[lambda req:ExecOutcome(True,text=report(),events=[dict(EVENT,status="completed")]),
                   lambda req:ideas("甲乙"),quota_exhausted,lambda req:ideas("丙丁戊")]
    first=wb.start_topic_research(pid,"海边","antigravity","story",model="gemini-4-neon-high",candidate_count=5)
    execute(wb,first)
    execute(wb,retry(wb,pid,first))
    assert [req.purpose for req in env.ag.calls]==["topic_search"]+["topic_research"]*3
    assert all("街角乐队" in r.prompt for r in env.ag.calls[1:])
    assert env.ag.calls[-1].schema["properties"]["candidates"]["minItems"]==3
    assert len(wb.topic_researches(pid)["runs"][0]["candidates"])==5


@pytest.mark.parametrize("model", sorted(search.OPENAI | search.GOOGLE | search.DEEPSEEK))
def test_api_contracts(tmp_path,monkeypatch,model):
    cfg=dict(binding="test",proxy="off",protocol="openai",id="test",base_url=search.OPENAI_BASE)
    if model in search.GOOGLE:
        cfg.update(protocol="gemini",base_url=search.GEMINI_BASE)
    if model in search.DEEPSEEK:
        cfg.update(base_url="https://api.deepseek.com")
    kind=search.channel("api:test",model,cfg)
    assert kind and not search.channel("api:test",model,dict(cfg,base_url="https://example.org"))
    req=request(tmp_path,model)
    executor=SimpleNamespace(db_path=Env(tmp_path).wb.db_path,key=lambda _: "mock")
    calls=[]
    def handle(r):
        body=json.loads(r.content)
        calls.append(str(r.url))
        assert r.method=="POST" and req.prompt in json.dumps(body,ensure_ascii=False)
        if model in search.GOOGLE:
            assert str(r.url)==search.GEMINI_BASE+"/models/"+model+":generateContent"
            assert body["tools"]==[{"google_search":{}}]
            meta=dict(webSearchQueries=["USA"],searchEntryPoint=dict(renderedContent="<div>Suggestions</div>"),
                      groundingChunks=[dict(web=dict(uri=URL,title=LINK["title"]))])
            return httpx.Response(200,json=dict(responseId="id",candidates=[dict(content=dict(parts=[dict(text=report())]),
                groundingMetadata=meta)],usageMetadata=dict(promptTokenCount=1,candidatesTokenCount=1,totalTokenCount=2)))
        assert body["model"]==model
        if model=="deepseek-flash":
            assert str(r.url)=="https://api.deepseek.com/chat/completions"
            assert body["tools"]==[dict(type="deepseek_web_search")]
            event=dict(type="deepseek_web_search",id="s",kind="search",query="USA",status="completed",sources=[LINK])
            msg=dict(content=report(),server_tool_calls=[dict(calls=[event])])
            return httpx.Response(200,json=dict(id="id",choices=[dict(message=msg,finish_reason="stop")]))
        assert str(r.url)==cfg["base_url"]+"/responses" and body["tools"]==[dict(type="web_search")]
        action=dict(type="search",query="USA")
        event=dict(type="web_search_call",status="completed",id="s",action=action)
        if model in search.OPENAI:
            assert body["include"]==["web_search_call.action.sources"]
            action.update(sources=[LINK])
        else:
            event.update(sources=[LINK])
        msg=dict(type="message",content=[dict(type="output_text",text=report())])
        return httpx.Response(200,json=dict(id="id",status="completed",output=[event,msg]))
    client=httpx.Client
    monkeypatch.setattr(httpx,"Client",lambda **kw:client(**dict(kw,transport=httpx.MockTransport(handle))))
    data=search.search_api(kind,executor,cfg,req)
    assert len(calls)==1 and data["requestId"]=="id" and data["events"] and data["links"]==[LINK]
    if model in search.GOOGLE:
        assert data["suggestions"]=="<div>Suggestions</div>"
        assert all(b"Suggestions" not in p.read_bytes() for p in req.workdir.iterdir() if p.is_file())


def test_dates_and_sources():
    day=date(2026,12,17)
    for kind,report_date,event,ok in [
        ("日历","2026-09-01","2026-12-25",True),("日历","2026-09-01","2027-01-17",False),
        ("宠物","2026-11-17","-",True),("宠物","2026-11-16","-",False),("事件","2026-12-09","-",False),
        ("话题","2026-12-03","-",True),("事件","2026-12-18","-",False)]:
        line=f"{kind}|乐队|{report_date}|{event}|演奏|人气未知|{URL}"
        assert bool(search.results(line,[LINK],day))==ok
        assert not search.results(line+"/fake",[LINK],day)
        assert not search.results(line,[],day)


@pytest.mark.parametrize("size",[1,5])
def test_one_search_per_round_even_after_retry(tmp_path,size):
    env=Env(tmp_path)
    wb=env.wb
    pid=wb.create_project("puggy","保密项目")["projectId"]
    def create(text):
        def step(req):
            assert "街角乐队" in req.prompt and URL not in req.prompt
            cards=ideas(text)
            for c in cards["candidates"]:
                c["hotspot_use"]=dict(sources=["H1"],reason="参考演奏场景")
            return cards
        return step
    env.codex.script=[lambda req:ExecOutcome(True,text=report(),events=[EVENT])]
    env.codex.script+=[create("甲")] if size==1 else [create("甲乙"),quota_exhausted,create("丙丁戊")]
    turn=wb.start_topic_research(pid,"保密剧本","codex","research",model="gpt-6-astra",candidate_count=size)
    execute(wb,turn)
    if size==5:
        execute(wb,retry(wb,pid,turn))
    run=wb.topic_researches(pid)["runs"][0]
    assert run["status"]=="succeeded" and run["search"]["state"]=="ready"
    assert len(run["candidates"])==size and run["candidates"][0]["hotspotUse"]["sources"]==["H1"]
    public=[req for req in env.codex.calls if req.purpose=="topic_search"]
    assert len(public)==1 and not public[0].images and not public[0].videos
    assert all(s not in public[0].prompt for s in ("保密",pid,str(tmp_path),"weight","W001"))
    assert len(env.codex.calls)==(2 if size==1 else 4)


@pytest.mark.parametrize("state",["off","failed","unverified","empty","pending","google"])
def test_fallback_and_separate_google(tmp_path,monkeypatch,state):
    env=Env(tmp_path)
    wb=env.wb
    pid=wb.create_project("puggy","隔离")["projectId"]
    if state=="google":
        monkeypatch.setattr(search,"channel",lambda *args:"gemini")
        monkeypatch.setattr(search,"search_api",lambda *args:dict(events=["USA"],text="独立结果",links=[LINK],suggestions="建议区"))
    elif state!="off":
        reply=dict(failed=ExecOutcome(False,error_class="unavailable"),pending=ExecOutcome(False,error_class="submission_unknown"),
                   unverified=ExecOutcome(True,text=report()),empty=ExecOutcome(True,text="no match",events=[EVENT]))
        env.codex.script=[lambda req:reply[state]]
    env.codex.script.append(lambda req:ideas("甲"))
    first=wb.start_topic_research(pid,"故事","codex","draft",model="gpt-6-astra",candidate_count=1,
                                  online=state!="off",viewer="browser")
    execute(wb,first)
    if state=="pending":
        execute(wb,retry(wb,pid,first))
    run=wb.topic_researches(pid,viewer="browser")["runs"][0]
    assert run["search"]["state"]==state
    if state=="pending":
        assert run["status"]=="failed" and len(env.codex.calls)==1
        return
    assert run["status"]=="succeeded" and len(env.codex.calls)==(1 if state in ("off","google") else 2)
    if state=="google":
        assert run["search"]["google"]["text"]=="独立结果"
        with env.db() as db:
            saved=db.execute("SELECT search FROM sp_round").fetchone()[0]
        other=json.dumps(wb.topic_researches(pid,viewer="other"),ensure_ascii=False)
        for value in ("独立结果","建议区",URL):
            assert value not in saved and value not in other and value not in env.codex.calls[-1].prompt


def test_resume_only_gets_original_response(tmp_path,monkeypatch):
    cfg=dict(binding="old",protocol="openai",proxy="off",base_url=search.OPENAI_BASE)
    wb=SimpleNamespace(executors={"api:original": SimpleNamespace(config=lambda:cfg,key=lambda _: "mock")})
    calls=[]
    def handle(req):
        calls.append((req.method,req.url.path))
        if req.method=="POST":
            return httpx.Response(200,json=dict(id="resp_test",status="queued"))
        return httpx.Response(200,json=dict(id="resp_test",status="completed",output=[
            dict(type="web_search_call",status="completed",id="s",action=dict(type="search",query="USA",sources=[LINK])),
            dict(type="message",content=[dict(type="output_text",text=report())])]))
    client=httpx.Client
    monkeypatch.setattr(httpx,"Client",lambda **kw:client(**dict(kw,transport=httpx.MockTransport(handle))))
    req=request(tmp_path,"gpt-6-astra")
    req.connection["binding"]="old"
    saved=search.search_api("openai",wb.executors["api:original"],cfg,req)
    saved.update(provider="api:original",model=req.model)
    cfg.update(binding="new")
    assert search.recover_search(wb,saved,30) is None
    cfg.update(binding="old")
    assert search.recover_search(wb,saved,30)["events"]==["s"]
    assert calls==[("POST","/v1/responses"),("GET","/v1/responses/resp_test")]


def test_stopped_during_search_reuses_receipt(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    pid=wb.create_project("puggy","隔离")["projectId"]
    first=wb.start_topic_research(pid,"故事","codex","draft",model="gpt-6-astra",candidate_count=1)
    def stop(req):
        wb.stop_free_chat(pid,first["turnId"],first["attemptId"])
        return ExecOutcome(True,text=report(),events=[EVENT])
    env.codex.script=[stop,lambda req:ideas("甲")]
    execute(wb,first)
    assert len(env.codex.calls)==1 and wb.topic_researches(pid)["runs"][0]["status"]=="stopped"
    execute(wb,retry(wb,pid,first))
    run=wb.topic_researches(pid)["runs"][0]
    assert run["status"]=="succeeded" and run["search"]["state"]=="ready"
    assert [req.purpose for req in env.codex.calls]==["topic_search","topic_research"]
