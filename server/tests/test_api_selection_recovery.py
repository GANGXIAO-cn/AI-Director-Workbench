"""Dispatch and recovery at actual model boundaries, without production credentials."""
import json

import httpx
import pytest

from helpers import Env
from test_continuous_finishing import finishing_fixture
from test_kickoff_checks import setup_case, report
from workbench.db import transaction
from workbench.errors import Conflict
from workbench.executors.base import ExecRequest
from workbench.executors.fake import STORY, draft, review, sections, official_segment_text
from workbench.apiimages import OpenAIImageAPIProvider


def connection(wb, bearer=False):
    pid = wb.save_provider("验收接口", "https://example.invalid/v1" if bearer else "http://localhost/v1",
                           "bearer" if bearer else "local")["id"]
    with transaction(wb.db_path) as db:
        db.execute("UPDATE api_provider SET models=? WHERE id=?", (json.dumps(["first", "second"]), pid))
    return "api:" + pid


def transport(monkeypatch, handle):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs))


def reply(content, finish="stop"):
    return httpx.Response(200, json={"choices":[{"finish_reason":finish, "message":{"content":content}}]})


@pytest.mark.parametrize("legacy", [False, True])
def test_comparison_keeps_each_authors_connection_and_role_on_retry(tmp_path, monkeypatch, legacy):
    env = Env(tmp_path)
    wb = env.wb
    left, right = connection(wb), connection(wb)
    _, eid = env.new_episode(plan={"create":{"provider":left,"model":"first"}, "review":{"provider":right,"model":"second"}})
    aid = env.art(eid, "story")["id"]
    base = wb.save_manual(aid, None, STORY, "source")["versionId"]
    if legacy:
        enqueue = wb._enqueue_snapshot
        def old_enqueue(db, header, entries, counted):
            if header["provider"] == right:
                header = dict(header, executorConnection=wb.run_connection(left, "first"))
                db.execute("UPDATE task SET executor_plan=json_remove(executor_plan,'$.creationRole') WHERE id=?", (header["taskId"],))
            return enqueue(db, header, entries, counted)
        monkeypatch.setattr(wb, "_enqueue_snapshot", old_enqueue)
    a, b = wb.start_story_comparison(base, "pair")["runIds"]
    if legacy:
        monkeypatch.setattr(wb, "_enqueue_snapshot", enqueue)
    manifests = [wb.run_manifest(r)["manifest"] for r in (a,b)]
    assert manifests[0]["inputs"] == manifests[1]["inputs"]
    if not legacy:
        assert manifests[1]["executorConnection"] == wb.run_connection(right, "second")
    sent = []
    def limited(req):
        sent.append(json.loads(req.content)["model"])
        return httpx.Response(429, json={"error":{"code":"insufficient_quota"}})
    transport(monkeypatch, limited)
    wb.execute_run(b)
    assert sent == ["second"] and env.art(eid,"story")["comparisons"][1]["status"] == "waiting_quota"
    wb.save_stage_executor(aid, "create", "antigravity", "new-left")
    wb.save_stage_executor(aid, "review", "codex", "new-right")
    retry = wb.retry_run(b)["runId"]
    wb.execute_run(retry)
    wb.execute_run(a)
    assert [req.model for req in env.codex.calls] == ["new-right"]
    assert [req.model for req in env.ag.calls] == ["new-left"]
    assert [c["status"] for c in env.art(eid,"story")["comparisons"]] == ["succeeded","succeeded"]
    assert sent == ["second"]


def test_quota_retry_uses_saved_second_model_and_unknown_receipt_stays_original(tmp_path, monkeypatch):
    env = Env(tmp_path)
    wb = env.wb
    _, eid = env.new_episode()
    api = connection(wb)
    aid = env.art(eid, "story")["id"]
    wb.save_stage_executor(aid, "create", api, "first")
    sent = []
    def handle(req):
        sent.append(json.loads(req.content)["model"])
        if len(sent) == 1:
            return httpx.Response(429,json={"error":{"code":"insufficient_quota"}})
        raise httpx.ReadTimeout("connection lost", request=req)
    transport(monkeypatch, handle)
    job = wb.create_task(eid,"story","起草")
    wb.execute_run(job["runId"])
    wb.save_stage_executor(aid,"create",api,"second")
    retry = wb.retry_run(job["runId"])
    wb.execute_run(retry["runId"])
    wb.save_stage_executor(aid,"create","codex")
    with pytest.raises(Conflict, match="原任务"):
        wb.retry_run(retry["runId"])
    assert sent == ["first","second"] and not env.codex.calls
    assert wb.run_manifest(retry["runId"])["manifest"]["requestedModel"] == "second"


def test_mid_segment_cli_to_api_and_format_repair_keep_original_text(tmp_path, monkeypatch):
    env,case,_,_=finishing_fixture(tmp_path,through_plan=True)
    wb,eid=env.wb,case['eid']
    api = connection(wb)
    aid=env.art(eid,"prompts")["id"]
    wb.save_stage_executor(aid,"create","codex","old")
    def first(req):
        sid, = json.loads(sections(req.prompt)["prompt_scaffold"])
        wb.save_stage_executor(aid,"create",api,"second")
        return draft(req,segments=json.dumps({sid:{"txt":official_segment_text(json.loads(sections(req.prompt)["plan_layout"])["shots"],"The dog looks up."),"sound":{}}}))
    env.codex.script = [first]
    sent = []
    def handle(req):
        body=json.loads(req.content)
        sent.append(body)
        assert body["model"] == "second"
        assert "Return one JSON object matching this schema" not in body["messages"][0]["content"]
        if len(sent) == 1:
            return reply('{"segments": "独有的原回复')
        assert '独有的原回复' in body["messages"][0]["content"]
        return reply(json.dumps({"segments":{"G02":{"txt":official_segment_text([1],"The dog turns around."),"sound":{}}}}))
    transport(monkeypatch,handle)
    job=wb.create_task(eid,"prompts","逐段起草",rebuild=True,prompt_images=False)
    wb.execute_run(job["runId"])
    with env.db() as db:
        assert db.execute("SELECT status FROM run WHERE id=?",(job["runId"],)).fetchone()[0]=="succeeded"
    assert len(sent)==2


@pytest.mark.parametrize("content,finish,reason", [("", "stop", "empty_response"), ("cut", "length", "truncated_response"),
                                                   ("bad", "stop", "schema")])
def test_api_reply_classification_and_original(tmp_path, monkeypatch, content, finish, reason):
    wb=Env(tmp_path).wb
    api=connection(wb)
    transport(monkeypatch,lambda req:reply(content,finish))
    work=tmp_path/"work"
    result=wb.executors[api].start(ExecRequest("r","create","draft","test",None,"new",work,model="second"))
    assert not result.ok and result.error_class==reason
    if content:
        assert (tmp_path/"raw-response-1.txt").read_text()==content


def test_saved_key_wakes_original_connection_and_kickoff_reports_its_name(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    api=connection(wb,bearer=True)
    source=setup_case(env)
    check=wb.kickoff_check_view(source)
    failed=wb.kickoff_check_run(source,check["basis"],api,"second")
    assert failed["state"]=="failed" and failed["model"]=="second"
    assert "验收接口" in failed["error"] and "密钥" in failed["error"] and "终端" not in failed["error"]
    block=wb._recovery_block("run:kickoff:expert","auth",provider=api,role="kickoff")
    wb.set_provider_key(api[4:],1,"test-key")
    with env.db() as db:
        assert wb._provider_switched(db,{},block)


def test_kickoff_uses_updated_expert_without_replacing_other_roles(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    source=setup_case(env)
    job=wb.quick_start_prepare(source['project_id'],source['idea_text'],'new',
                               selections={'executor_plan':{'create':{'provider':'codex','model':'writer'}}})
    plan=wb.executor_defaults()
    plan['expert']={'provider':'antigravity','model':'new-expert','effort':None}
    wb.save_executor_defaults(plan)
    def first(req):
        wb.save_episode_expert(job['episodeId'], 'codex', 'adjuster')
        assert wb.episode_expert(job['episodeId'])['model']=='adjuster'
        return report(req)
    env.ag.script=[first]
    env.codex.script=[lambda req:{"idea":"主人公举起写字板。"}, lambda req:{"checks":[dict(
        key="dialogue",verdict="compatible",settingQuote="全片无对白",requestQuote="举起写字板",reason="用动作表达")] }]
    wb._continuous_kickoff(job['continuousId'])
    assert env.ag.calls[0].purpose=='kickoff_check' and env.ag.calls[0].model=='new-expert'
    assert [(r.purpose,r.model) for r in env.codex.calls]==[('kickoff_adjust','adjuster'),('kickoff_check','adjuster')]
    assert wb.episode_view(job['episodeId'])['kickoff']['executor_plan']['create']['model']=='writer'


def test_project_topic_top_up_and_retry_follow_latest_saved_selection(tmp_path):
    env=Env(tmp_path)
    wb=env.wb
    pid,_=env.new_episode()
    def cards(names):
        return {"candidates":[dict(title=n,premise=n,mechanism="追赶",motivation="取回",difference="结局不同",
                                    reference_id="R1",runtime=dict(form="长篇",minSeconds=240,maxSeconds=240)) for n in names]}
    def first(req):
        wb.save_chat_selection(pid,"topic_research","antigravity","next")
        return cards("甲")
    env.codex.script=[first]
    env.ag.script=[lambda req:cards("乙")]
    old=wb.start_topic_research(pid,"选题","codex","original",candidate_count=2,model="old")
    wb.stop_free_chat(pid,old["turnId"],old["attemptId"])
    turn=wb.retry_free_chat(pid,old["turnId"],old["attemptId"],"retry",provider="codex",model="selected")
    wb.execute_free_chat(turn["turnId"],turn["attemptId"])
    assert env.codex.calls[0].model=="selected" and env.ag.calls[0].model=="next"
    assert wb.topic_researches(pid)["runs"][0]["status"]=="succeeded"
    job=wb.send_free_chat(pid,"继续对话","codex",model="earlier")
    wb.stop_free_chat(pid,job["turnId"],job["attemptId"])
    retry=wb.retry_free_chat(pid,job["turnId"],job["attemptId"],provider="antigravity",model="chosen")
    wb.execute_free_chat(retry["turnId"],retry["attemptId"])
    assert env.ag.calls[-1].model=="chosen"


def test_image_channel_switch_and_server_credentials(tmp_path, monkeypatch):
    env=Env(tmp_path)
    wb=env.wb
    _,eid=env.new_episode()
    api=OpenAIImageAPIProvider(wb.store.root/"image-api")
    wb.image_providers_map[api.name]=api
    monkeypatch.delenv("OPENAI_API_KEY",raising=False)
    wb.credentials.set("OPENAI_API_KEY","fixture")
    assert api.settings()["keyConfigured"]
    model=api.capabilities["models"][1]
    pid = wb.save_provider("OpenAI", "https://api.openai.com/v1", "bearer")["id"]
    binding = next(p["binding"] for p in wb.api_providers() if p["id"] == pid)
    wb.set_role_model_enabled("api:"+pid, model, True, binding)
    wb.save_episode_image_channel(eid,api.name,model)
    state=dict(episode_id=eid,cursor={})
    with env.db() as db:
        assert wb._provider_switched(db,state,dict(role="image",kind="quota",provider=api.name,model="old"))
        assert not wb._provider_switched(db,state,dict(role="image",kind="quota",provider=api.name,model=model))


def test_model_capabilities_and_scrubbed_error(tmp_path,monkeypatch):
    wb=Env(tmp_path).wb
    api=connection(wb,True)
    wb.set_provider_key(api[4:],1,"fixture-private-token")
    wb.label_provider_model(api[4:],2,"first",["language"],[])
    wb.label_provider_model(api[4:],2,"second",["vision","effort:high"],[])
    adapter=wb.executors[api]
    assert not adapter.supports_images("first") and adapter.supports_images("second")
    assert wb._text_catalog()[api]["models"][1]["efforts"]==[None,"high"]
    transport(monkeypatch,lambda req:httpx.Response(404,json={"error":{"code":"model_not_found","message":"bad fixture-private-token"}}))
    result=adapter.start(ExecRequest("r","review","review","问",None,"new",tmp_path/"work",model="second"))
    assert result.error_class=="model_not_found" and "fixture-private-token" not in result.diagnostic

def test_storyboard_batch_switch_preserves_completed_shots(tmp_path,monkeypatch):
    from test_planwriting import make_shooting_episode
    specs=[dict(id=f"SEG0{i}",order=i,sceneId=f"S0{i}",duration_ms=5000,action="开门") for i in (1,2)]
    env,_,eid=make_shooting_episode(tmp_path,specs)
    wb=env.wb
    api=connection(wb)
    aid=env.art(eid,"plan")["id"]
    def batch(sid):
        return dict(segments=[dict(id=sid,strategy="flex",purpose="开门")],
                    shots=[dict(segment=sid,duration_ms=3000,camera="中景",action="猫推开门",attention="猫",
                                txtAnchor="猫推开门",continuity="接前镜",visibleRoles=["milo"],propStates={}),
                            dict(segment=sid,duration_ms=2000,camera="近景",action="猫进门",attention="猫",
                                 txtAnchor="猫进门",continuity="接前镜",visibleRoles=["milo"],propStates={})])
    def first(req):
        assert req.schema
        wb.save_stage_executor(aid,"create",api,"second")
        return draft(req,**{k:json.dumps(v) for k,v in batch("SEG01").items()})
    sent=[]
    def handle(req):
        body=json.loads(req.content)
        sent.append(body["model"])
        assert "Return one JSON object matching this schema" not in body["messages"][0]["content"]
        return reply(json.dumps(batch("SEG02")))
    env.codex.script=[first]
    transport(monkeypatch,handle)
    job=wb.create_task(eid,"plan","设计分镜")
    wb.execute_run(job["runId"])
    shots=env.art(eid,"plan")["versions"][-1]["content"]["shots"]
    assert [s["id"] for s in shots]==["SEG01_S01","SEG01_S02","SEG02_S01","SEG02_S02"]
    assert len(env.codex.calls)==1 and sent==["second"]


@pytest.mark.parametrize("mode", ["manual","expert"])
@pytest.mark.parametrize("routing", ["local","mixed","api"])
def test_same_story_adoption_across_model_selections(tmp_path,monkeypatch,routing,mode):
    env=Env(tmp_path)
    wb=env.wb
    api=connection(wb)
    def slot(role):
        if routing=="api" or (routing=="mixed" and role=="review"):
            return dict(provider=api,model=role)
        return dict(provider="codex",model=role)
    plan={role:slot(role) for role in ("create","review","expert")}
    _,eid=env.new_episode(plan=plan)
    received=[]
    def handle(http_request):
        body=json.loads(http_request.content)
        role=body["model"]
        received.append(role)
        prompt=body["messages"][0]["content"]
        req=ExecRequest("fixture",role,role,prompt,None,"new",tmp_path)
        if role=="create":
            answer=draft(req)
        elif role=="review":
            answer=review(req)
            answer["pass"]=answer.pop("pass_")
        else:
            answer=dict(kind="discussion",changes=[],directorRequest="",reply=json.dumps(dict(action="adopt",reason="已核对故事稿")))
        return reply(json.dumps(answer))
    transport(monkeypatch,handle)
    job=wb.create_task(eid,"story","起草故事方向")
    env.drain(job["runId"])
    story=env.art(eid,"story")
    version=story["versions"][-1]
    if mode=="manual":
        env.drain(wb.submit_review(version["id"],"review")["runId"])
        wb.adopt(story["id"],version["id"],None,"adopt",and_continue=True)
    else:
        # Stop the driver after the story stage, keeping its actual review and adoption code.
        monkeypatch.setattr(wb,"_advance_continuous",lambda cid:cid)
        cid=wb.start_continuous(eid)
        wb._continuous_adopt(cid,"story",version["id"])
    assert wb.adoption_gate(version["id"])["review"]
    assert env.art(eid,"story")["adopted_version_id"]==version["id"]
    assert version["content"]["title"]==STORY["title"]
    assert received==[r for r in (["create","review","expert"] if mode=="expert" else ["create","review"]) if plan[r]["provider"]==api]


def test_server_env_migrates_legacy_once_and_keeps_other_settings(tmp_path,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from workbench.local_credentials import LocalCredentials
    target=tmp_path/"server"/".env"
    target.parent.mkdir()
    target.write_text("# server settings\nPORT=8765\nOPENAI_ORG_ID='current'\n")
    monkeypatch.setenv("ADW_ENV_FILE",str(target))
    legacy=tmp_path/"credentials.local.json"
    legacy.write_text(json.dumps(dict(OPENAI_ORG_ID="stale",ADW_H3_KEY_SAMPLE="legacy")))
    store=LocalCredentials(tmp_path)
    assert store.path==target and store.get("OPENAI_ORG_ID")=="current"
    assert store.get("ADW_H3_KEY_SAMPLE")=="legacy"
    store.forget("ADW_H3_KEY_SAMPLE")
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda name:store.set(name,"d'\\a$#=b"),["FIRST_KEY","SECOND_KEY"]))
    reopened=LocalCredentials(tmp_path)
    assert reopened.get("ADW_H3_KEY_SAMPLE") is None
    assert all(reopened.get(k)=="d'\\a$#=b" for k in ("FIRST_KEY","SECOND_KEY"))
    assert "# server settings\nPORT=8765" in target.read_text()
    assert target.stat().st_mode & 0o777==0o600


def test_official_image_and_chat_share_only_official_credentials(tmp_path,monkeypatch):
    from workbench.providers import OPENAI_BASE
    env=Env(tmp_path)
    wb=env.wb
    monkeypatch.delenv("OPENAI_API_KEY",raising=False)
    other=connection(wb,True)
    wb.set_provider_key(other[4:],1,"other-account")
    image=OpenAIImageAPIProvider(wb.store.root/"image-api")
    assert not image.settings()["keyConfigured"]
    official=wb.save_provider("OpenAI",OPENAI_BASE,"bearer")["id"]
    wb.set_provider_key(official,1,"official-test")
    assert image._credentials()["OPENAI_API_KEY"]=="official-test"
    assert wb.credentials.path.name==".env"
    assert not (wb.store.root/"credentials.local.json").exists()
    second=wb.save_provider("other official account",OPENAI_BASE,"bearer")["id"]
    assert not image.settings()["keyConfigured"]
    wb.credentials.set("OPENAI_API_KEY","shared-test")
    assert image._credentials()["OPENAI_API_KEY"]=="shared-test"
    second_adapter=wb.executors["api:"+second]
    assert second_adapter.key(second_adapter.config())=="shared-test"
    assert wb.executors[other].key(wb.executors[other].config())=="other-account"


def test_kickoff_restart_keeps_submitted_request(tmp_path):
    from workbench.kickoffchecks import dispatch_id
    from workbench.executors.chat_api import UNKNOWN_REPLY
    env=Env(tmp_path)
    wb=env.wb
    source=setup_case(env)
    basis=wb.kickoff_check_view(source)["basis"]
    api=connection(wb)
    token="original"
    with transaction(wb.db_path) as db:
        db.execute("INSERT INTO kickoff_check(basis,project_id,display_code,state,token,provider,model) VALUES(?,?,?,'running',?,?,?)",
                   (basis,source["project_id"],source["display_code"],token,api,"first"))
    marker=wb.store.run_dir(dispatch_id(basis,token))/"work"/"api-dispatch-1.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps(dict(provider=api,model="first",state="submitted",requestId="existing")))
    restarted=Env(tmp_path)
    check=restarted.wb.kickoff_check_run(source,basis,"codex",command_id="new")
    assert (check["error"],check["errorClass"],check["model"])==(UNKNOWN_REPLY,"submission_unknown","first")
    assert not restarted.codex.calls


def test_switched_image_channel_queries_original_receipt(tmp_path,monkeypatch):
    from workbench.images import FakeImageProvider, ImageOutcome
    env=Env(tmp_path,image_script=["disconnect"])
    wb=env.wb
    _,eid=env.new_episode()
    alternate=FakeImageProvider("alternate")
    wb.image_providers_map[alternate.name]=alternate
    batch=wb.create_batch(eid,env.images.name,"generate",[dict(prompt="一盏灯")],"64x64")
    bid=batch["batchId"]
    wb.authorize_batch(bid,batch["summaryHash"],"auth")
    wb.execute_batch(bid)
    pending=wb.batch_view(bid)
    req=pending["requests"][0]
    assert req["state"]=="unknown"
    wb.save_episode_image_channel(eid,alternate.name)
    assert wb._replacement_image_batch("test",eid,pending,req) is None
    queries=[]
    def inspect(rid):
        queries.append(rid)
        return ImageOutcome("succeeded",env.images.completed[rid],"original-remote-task")
    monkeypatch.setattr(env.images,"inspect",inspect)
    wb.settle_unknown_requests([bid])
    assert queries==[req["local_request_id"]]
    assert wb.batch_view(bid)["state"]=="completed" and env.images.sent==1 and alternate.sent==0


def test_dotenv_deepseek_key_is_scoped_to_official_service(tmp_path):
    from workbench.local_credentials import LocalCredentials
    from workbench.providers import provider_key
    keys=LocalCredentials(tmp_path)
    keys.set("DeepSeek_KEY","fixture-deepseek")
    config=dict(id="id",binding="b",auth="bearer",base_url="https://api.deepseek.com")
    assert provider_key(config,keys)=="fixture-deepseek"
    assert not provider_key(dict(config,base_url="https://example.invalid/v1"),keys)
