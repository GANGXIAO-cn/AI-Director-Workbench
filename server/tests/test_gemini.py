import base64
import gzip
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from PIL import Image

from helpers import Env
from workbench import gemini, gemini_billing as bill
from workbench.db import connect, initialize
from workbench.errors import Rejected
from workbench.executors.base import ExecRequest
from workbench.gemini_images import GeminiImageProvider, fit_image
from workbench.providers import GEMINI_BASE


def picture(size):
    stream = io.BytesIO()
    Image.new("RGB", size, "orange").save(stream, "PNG")
    return stream.getvalue()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_ENV_FILE", str(tmp_path / "test.env"))
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    wb = Env(tmp_path).wb
    pid = wb.save_provider("Google", GEMINI_BASE, "bearer", protocol="gemini")["id"]
    return wb, pid


def mock_http(monkeypatch, handler):
    client = httpx.Client
    def make_client(**kwargs):
        return client(**dict(kwargs, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(httpx, "Client", make_client)


def test_native_catalog_paging_and_gateway_key_scope(setup, monkeypatch):
    wb, pid = setup
    def handler(req):
        assert req.headers["x-goog-api-key"] == "fixture-key" and "authorization" not in req.headers
        page = req.url.params.get("pageToken")
        body = {"models":[{"name":"models/two"}]} if page=="next" else {
            "models":[{"name":"models/one"}], "nextPageToken":"next"}
        return httpx.Response(200, content=gzip.compress(json.dumps(body).encode()), headers={"content-encoding":"gzip"})
    mock_http(monkeypatch, handler)
    assert wb.read_provider_models(pid,1,True)["ok"]
    assert [m["id"] for m in wb.api_providers()[0]["models"]]==["one","two"]
    wb.save_provider("网关","https://gateway.invalid/v1beta","bearer",pid,1,protocol="gemini")
    assert not wb.api_providers()[0]["keyConfigured"]


def test_native_model_sends_mp4_once_and_retains_unknown(setup, tmp_path, monkeypatch):
    wb,pid=setup
    executor = wb.executors["api:"+pid]
    clip=tmp_path/"clip.mp4"
    clip.write_bytes(b"MP4-fixture")
    attempted=[]
    def handler(req):
        parts=json.loads(req.content)["contents"][0]["parts"]
        assert parts[1]["inlineData"]["mimeType"]=="video/mp4"
        assert base64.b64decode(parts[1]["inlineData"]["data"])==clip.read_bytes()
        attempted.append(req.url.path)
        raise httpx.ReadTimeout("timeout")
    mock_http(monkeypatch,handler)
    req=ExecRequest("r","create","draft","观察视频",None,"ephemeral",tmp_path/"run",model="gemini-test",videos=[str(clip)])
    assert executor.start(req).error_class=="submission_unknown"
    assert executor.start(req).error_class=="submission_unknown"
    assert attempted==["/v1beta/models/gemini-test:generateContent"]


def test_concurrent_reservation_receipt_settlement_and_unlimited(tmp_path):
    db=tmp_path/"ledger.sqlite"
    initialize(db)
    policy=dict(pricing=True,limited=True,input="1",audio="2",output="3",image="10",limit="0.00012",maxOutput=10)
    bill.configure(db,"p","m",policy)
    barrier=Barrier(2)
    def try_reserve(i):
        barrier.wait()
        try:
            bill.reserve(db,"p","m",i,10,True,10)
            return i
        except Rejected:
            return None
    with ThreadPoolExecutor(2) as pool:
        won=[v for v in pool.map(try_reserve,["a","b"]) if v]
    assert len(won)==1
    receipt=dict(promptTokenCount=10,candidatesTokenCount=7,thoughtsTokenCount=3,
                 candidatesTokensDetails=[dict(modality="IMAGE",tokenCount=5)])
    bill.settle(db,won[0])
    with connect(db) as conn:
        assert bill.balances(conn,"p","m")==dict(settled=0,held=120,pending=1)
    for _ in range(2):
        bill.settle(db,won[0],receipt,image=True)
    with connect(db) as conn:
        assert bill.balances(conn,"p","m")==dict(settled=75,held=0,pending=0)
    bill.configure(db,"p","m",dict(policy,limited=False))
    for i in ("c","d"):
        assert bill.reserve(db,"p","m",i,None,True,10)==0
        bill.settle(db,i,receipt,image=True)
    with connect(db) as conn:
        assert bill.balances(conn,"p","m")["settled"]==225


def test_native_image_real_bytes_and_wrong_aspect(setup, monkeypatch):
    wb,pid=setup
    size=[(768,1376)]
    def handler(req):
        payload=json.loads(req.content)
        assert payload["generationConfig"]["imageConfig"]=={"aspectRatio":"9:16","imageSize":"1K"}
        encoded=base64.b64encode(picture(size[0])).decode()
        return httpx.Response(200,json={"responseId":"image-001","candidates":[{"content":{"parts":[
            {"inlineData":{"mimeType":"image/png","data":encoded}}]}}]})
    adapter=GeminiImageProvider(wb.db_path.parent/"gemini-images",transport=httpx.MockTransport(handler))
    adapter.save_settings(2,pid)
    req=dict(local_request_id="image-a",operation="generate",model="gemini-3.1-flash-image",inputs=[],prompt="A cat",size="864x1536",quality="medium")
    out=adapter.submit(req)
    assert out.state=="succeeded"
    assert Image.open(io.BytesIO(out.data)).size==(864,1536)
    assert adapter.inspect("image-a").data==out.data
    assert json.loads((adapter.root/"image-a"/"receipt.json").read_bytes())["centeredCropPixels"]==[0,12]
    size[0]=(1024,1536)
    assert adapter.submit(dict(req,local_request_id="image-b")).state=="failed"
    with pytest.raises(Rejected):
        adapter.validate_inputs(req["model"],range(15))


def test_uploaded_clip_is_reused_after_interrupted_generation(setup,tmp_path,monkeypatch):
    wb,pid = setup
    clip=tmp_path/"clip.mp4"
    clip.write_bytes(b"video fixture")
    monkeypatch.setattr(gemini,"INLINE_BUDGET",1)
    calls=[]
    def handler(req):
        calls.append(req.url.path)
        if req.url.path.startswith("/upload/"):
            return httpx.Response(200,headers={"x-goog-upload-url":GEMINI_BASE+"/upload-session"})
        if req.url.path.endswith("/upload-session"):
            assert req.content==clip.read_bytes()
            return httpx.Response(200,json={"file":{"name":"files/one","state":"ACTIVE","uri":"gs://test/one"}})
        if req.url.path.endswith("/files/one"):
            return httpx.Response(200,json={"name":"files/one","state":"ACTIVE","uri":"gs://test/one"})
        assert json.loads(req.content)["contents"][0]["parts"][-1]=={"fileData":{"mimeType":"video/mp4","fileUri":"gs://test/one"}}
        if calls.count(req.url.path)==1:
            raise httpx.ReadTimeout("fixture")
        return httpx.Response(200,json={"candidates":[{"content":{"parts":[{"text":'{"seen":true}'}]}}]})
    mock_http(monkeypatch,handler)
    ex=wb.executors["api:"+pid]
    for i in range(2):
        result=ex.start(ExecRequest("r","create","draft","observe",None,"ephemeral",tmp_path/f"attempt{i}"/"work",
                        model="gemini-test", videos=[str(clip)]))
        assert result.ok==bool(i)
    assert calls.count("/upload/v1beta/files")==1


def test_card_recovery_does_not_regenerate_successes(setup,tmp_path,monkeypatch):
    from workbench import remake_images
    from workbench.db import transaction
    from workbench.images import ImageOutcome
    from workbench.remake import RemakeStore

    wb,pid=setup
    store=RemakeStore(wb.db_path.parent,wb)
    initial=dict(id="test-session",step=2,models={},segments=[],assets=[
        dict(id=i,actionMode="generate",boundImageUrl="") for i in ("a","b")])
    store.save(initial)
    monkeypatch.setattr(store,"caption_asset",lambda *_: None)
    calls=[]
    results={}
    confirmed_empty=set()
    class Adapter:
        def cannot_retrieve(self,rid):
            return rid in confirmed_empty
        def submit(self,req):
            rid=req["local_request_id"]
            calls.append((req["prompt"],rid))
            if req["prompt"]=="b" and len(calls)==2:
                value=ImageOutcome("unknown",error="模拟超时")
            else:
                value=ImageOutcome("succeeded",picture((20,20)))
            results[rid]=value
            return value
        def inspect(self,rid):
            return results.get(rid)
    wb.image_providers_map["gemini-image-api"]=Adapter()
    for item in initial["assets"]:
        if item["id"]=="a":
            remake_images.dispatch(store,initial,item,"gemini-image-api",dict(prompt="a"))
        else:
            with pytest.raises(Rejected,match="30 秒"):
                remake_images.dispatch(store,initial,item,"gemini-image-api",dict(prompt="b"))
    remake_images.recover(store)
    assert len(calls)==2
    with transaction(wb.db_path) as db:
        db.execute("UPDATE remake_image_job SET due=0 WHERE state='active'")
    remake_images.recover(store)
    assert [c[0] for c in calls]==["a","b"]
    confirmed_empty.add(calls[-1][1])
    with transaction(wb.db_path) as db:
        db.execute("UPDATE remake_image_job SET due=0 WHERE state='active'")
    remake_images.recover(store)
    remake_images.recover(store)
    assert [c[0] for c in calls]==["a","b","b"]
    state=store.load(initial["id"])
    assert all(Path(item["boundImagePath"]).is_file() for item in state["assets"])
    with connect(wb.db_path) as db:
        assert {r["card"]:len(json.loads(r["attempts"])) for r in db.execute("SELECT * FROM remake_image_job")}=={"a":1,"b":2}


def test_workbench_batch_and_cost_limit_through_http(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from workbench.app import create_app
    monkeypatch.setenv("ADW_ENV_FILE", str(tmp_path/"test.env"))
    monkeypatch.setenv("GEMINI_API_KEY","test-secret")
    env=Env(tmp_path)
    wb=env.wb
    _,eid=env.new_episode()
    counts=[]
    cost_receipt=dict(promptTokenCount=10,candidatesTokenCount=9,thoughtsTokenCount=1,
                      candidatesTokensDetails=[dict(modality="IMAGE",tokenCount=7),dict(modality="TEXT",tokenCount=2)])
    def handler(req):
        if req.url.path.endswith(":countTokens"):
            return httpx.Response(200,json={"totalTokens":10})
        counts.append(req)
        png=base64.b64encode(picture((768,1376))).decode()
        return httpx.Response(200,json={"usageMetadata":cost_receipt,"candidates":[{"content":{"parts":[
            {"inlineData":{"mimeType":"image/png","data":png}}]}}]})

    provider=GeminiImageProvider(wb.db_path.parent/"gemini-images",transport=httpx.MockTransport(handler))
    wb.image_providers_map[provider.name]=provider
    model="gemini-3.1-flash-image"
    with TestClient(create_app(wb,inline_worker=True,token="t")) as client:
        def cmd(command,**params):
            response=client.post("/api/cmd/"+command,headers={"x-adw-token":"t"},json=params)
            assert response.status_code==200,response.text
            return response.json()
        pid=cmd("save_provider",name="native",address=GEMINI_BASE,auth="bearer",protocol="gemini")["id"]
        bound = next(p for p in wb.api_providers() if p["id"] == pid)
        cmd("set_role_model_enabled", provider="api:"+pid, model=model, enabled=True, binding=bound["binding"])
        cmd("save_image_provider_settings",provider=provider.name,max_concurrency=2,connection_id=pid)
        cmd("save_gemini_price",provider_id=pid,model=model,policy=dict(limited=True,pricing=True,input=1,output=3,image=10,limit=".00011",maxOutput=10))
        req=wb.create_batch(eid,provider.name,"generate",[dict(prompt="one"),dict(prompt="two")],"864x1536",model=model)
        wb.authorize_batch(req["batchId"],req["summaryHash"],"authorize")
        result=wb.execute_batch(req["batchId"])
        assert result["state"]=="partially_succeeded" and len(counts)==1
        actual=wb.gemini_price(pid,model)
        assert actual["settled"]==89 and actual["held"]==0
        assert actual["receipts"][0]["counts"]==dict(input=10,audio=0,output=2,thinking=1,image=7)


def test_non_google_video_connection_receives_complete_clip(setup,tmp_path,monkeypatch):
    wb,_=setup
    pid=wb.save_provider("兼容视频", "http://localhost/v1","local")["id"]
    binding=wb.executors["api:"+pid].config()["binding"]
    wb.set_role_model_enabled("api:"+pid,"video-test",True,binding)
    wb.label_provider_model(pid,1,"video-test",["video"],[])
    clip=tmp_path/"example.mp4"
    clip.write_bytes(b"video fixture")
    def handler(req):
        assert req.url.path=="/v1/chat/completions"
        part=json.loads(req.content)["messages"][0]["content"][-1]
        assert part["type"]=="video_url"
        assert base64.b64decode(part["video_url"]["url"].split(",")[1])==clip.read_bytes()
        return httpx.Response(200,json={"choices":[{"message":{"content":'{"seen": true}'}}]})
    mock_http(monkeypatch,handler)
    req=ExecRequest("r","create","draft","observe",None,"ephemeral",tmp_path/"run",model="video-test",videos=[clip])
    assert wb.executors["api:"+pid].start(req).structured=={"seen":True}


def test_failed_video_segment_resumes_only_missing_segment_without_sound_templates(tmp_path):
    from types import SimpleNamespace
    from workbench.remake import RemakeStore
    from workbench.executors.base import ExecOutcome
    import subprocess
    calls=[]
    class Reader:
        reads_images = True
        def start(self, req):
            assert req.images and not req.videos
            sid = req.images[0].parent.parent.name
            calls.append(sid)
            if sid=="S02" and calls.count(sid)==1:
                return ExecOutcome(False,error_class="unavailable",diagnostic="HTTP 503")
            return ExecOutcome(True,structured=dict(storyTheme="开门",brief="A door opens",characters=[],props=[],
                scenes=[],beats=[dict(action="The door opens.",sound="should not appear",dialogue="")]))
    store=RemakeStore(tmp_path,SimpleNamespace(executors={"test":Reader()}))
    source = tmp_path/"short.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=64x32:r=4:d=2",str(source)],check=True)
    clips=[]
    state=dict(id="test-run",models=dict(visionModel='["test","model"]'),video=dict(path=str(source),hasAudio=False),segments=[])
    for i in (1,2):
        sid="S0"+str(i)
        clips.append((sid,tmp_path/(sid+".mp4")))
        state["segments"].append(dict(id=sid,start=i-1,end=i,duration=1))
    with pytest.raises(Rejected,match="S02"):
        store._recognize_with_model(state,clips)
    store._recognize_with_model(state,clips)
    assert calls==["S01","S02","S02"]
    assert state["backgroundDescriptions"]["S01"]["soundscape"]=="原片无音轨。"
    state["models"]["visionModel"]='["missing","model"]'
    with pytest.raises(Rejected,match="看画面"):
        store._recognize_with_model(state,clips)


def test_itemized_inputs_and_resolution_price(tmp_path):
    db = tmp_path / "ledger.sqlite"
    initialize(db)
    prices = dict(pricing=True, limited=True, input=1, audio=2, imageInput=3, videoInput=4,
                  output=5, perImage2K=".01", limit=1, maxOutput=100)
    bill.configure(db, "p", "m", prices)
    assert bill.reserve(db, "p", "m", "tier", 10, True, 100, tier="2K") == 10540
    usage = dict(promptTokenCount=10, promptTokensDetails=[
        dict(modality="IMAGE", tokenCount=3), dict(modality="AUDIO", tokenCount=2),
        dict(modality="VIDEO", tokenCount=1)], candidatesTokenCount=40, thoughtsTokenCount=3,
        candidatesTokensDetails=[dict(modality="IMAGE", tokenCount=35)])
    bill.settle(db, "tier", usage, image=True)
    with connect(db) as conn:
        row = bill.account(conn, "p", "m")["receipts"][0]
    assert row["fees"] == dict(input=4, audio=4, imageInput=9, videoInput=4, image=10000, output=25, thinking=15)
    assert row["settled"] == sum(row["fees"].values())


def test_remake_default_is_independent_and_applies_only_to_new_sessions(setup, tmp_path, monkeypatch):
    from workbench.remake import RemakeStore
    from workbench import remake as engine
    wb, pid = setup
    provider = "api:" + pid
    binding = wb.api_providers()[0]["binding"]
    model = "gemini-3.1-flash-lite"
    wb.set_role_model_enabled(provider, model, True, binding)
    wb.label_provider_model(pid,1,model,["effort:low","effort:medium"],[])
    slot = dict(provider=provider, model=model, effort="low")
    roles = wb.executor_defaults()
    wb.save_executor_defaults(roles, remake=slot)
    assert wb.executor_defaults() == roles
    assert wb.model_catalog(video_only=True)["remakeDefault"] == slot
    wb.save_executor_defaults(roles)
    store = RemakeStore(tmp_path, wb)
    sample = tmp_path / "sample.mp4"
    sample.write_bytes(b"synthetic")
    monkeypatch.setattr(engine, "probe_video", lambda p: dict(aspect="16:9", duration=4, hasAudio=False))
    monkeypatch.setattr(engine, "detect_cuts_and_waveform", lambda *a, **kw: dict(segments=[], threshold=0.1, sceneCuts=[], silencePoints=[], waveform=[]))
    def create(**kwargs):
        return store.create_session(video_bytes_path=sample, original_filename="sample.mp4",
                                    project_id="test", project_name="test", **kwargs)
    first = create()
    assert json.loads(first["models"]["visionModel"]) == [provider, model]
    assert json.loads(first["models"]["promptModel"]) == [roles["create"]["provider"], roles["create"]["model"]]
    assert first["models"]["visionEffort"] == "low"
    wb.save_executor_defaults(roles, remake={**slot, "effort":"medium"})
    assert store.load(first["id"])["models"]["visionEffort"] == "low"
    assert create()["models"]["visionEffort"] == "medium"
    with pytest.raises(Rejected,match="看画面"):
        create(models={"visionModel":'["antigravity","example"]'})
    changed = store.update_models(first["id"], {"visionEffort":""})
    assert changed["models"]["visionEffort"] == ""
    assert changed["models"]["promptModel"] == first["models"]["promptModel"]
    writer = dict(slot, effort="low")
    wb.save_remake_defaults(writing=writer)
    assert wb.executor_defaults() == roles
    normal = dict(roles, create=dict(slot, effort="medium"))
    wb.save_executor_defaults(normal)
    catalog = wb.model_catalog(video_only=True)
    assert catalog["writingDefault"] == writer and catalog["remakeDefault"]["effort"] == "medium"
    new = create()
    assert json.loads(new["models"]["promptModel"]) == [provider, model]
    assert (new["models"]["visionEffort"], new["models"]["writingEffort"]) == ("medium", "low")
    assert store.load(first["id"])["models"]["promptModel"] == first["models"]["promptModel"]
    with pytest.raises(Rejected):
        wb.save_remake_defaults(vision=slot, writing=dict(slot, effort="not-enabled"))
    assert wb.model_catalog(video_only=True)["remakeDefault"]["effort"] == "medium"


def test_existing_remake_writer_default_is_copied_only_once(tmp_path):
    import sqlite3
    from workbench.db import initialize
    db_path = tmp_path / "legacy.sqlite"
    old = dict(provider="api:old", model="old-writer", effort="low")
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE app_setting(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO app_setting VALUES(?,?)", ("executor-defaults", json.dumps({"create":old})))
    initialize(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE app_setting SET value=? WHERE key='executor-defaults'", (json.dumps({"create":dict(old,effort="high")}),))
    initialize(db_path)
    with sqlite3.connect(db_path) as db:
        assert json.loads(db.execute("SELECT value FROM app_setting WHERE key='remake-default-writer'").fetchone()[0]) == old


