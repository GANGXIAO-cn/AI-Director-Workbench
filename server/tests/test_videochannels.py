"""Channel integration. HTTP is replaced before any submission, including E62 replays."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from workbench import cloudtask, falvideo, videobudget, videochannels, videoplan, videosegment
from workbench.images import png_bytes
from workbench.storage import canonical, sha256_bytes, write_atomic
from workbench.videoqueue import VideoQueue

REAL_CLIENT = httpx.Client


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("ADW_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.delenv("FAL_KEY", raising=False)
    q = VideoQueue(tmp_path)
    videochannels.save(q, dict(id="fal", key="simulated-a"))
    return q


def account(q):
    with q.db() as db:
        return videochannels.account(q, db, dict(channel="fal", model=videochannels.FAL["model"]))


def prepared(n, duration=35, resolution="480p", audio=True):
    seg = dict(id="A", prompt="Image 1 opens the window. Keep the sign “开门”.", refs=[],
               videoProfile=dict(format="happywan", maxSeconds=45, maxImages=50, maxTotal=70),
               params=dict(ratio="9:16", duration=duration, resolution=resolution, audio=audio))
    assets, inputs = {}, {}
    for i in range(1, n+1):
        path = f"{i}.png"
        raw = png_bytes(16, 16, (i, 20, 4))
        inputs[path] = raw
        assets[str(i)] = dict(id=str(i), path=path, name=path, sha256=sha256_bytes(raw), kind="image")
        seg["refs"].append(dict(label=f"Image {i}", assetId=str(i)))
    return seg, assets, inputs


def fixture_delivery(q, source):
    seg, assets, inputs = source
    root = q.data / "delivery"
    root.mkdir(exist_ok=True)
    episode = dict(schema_version=2, aspect_ratio="9:16", videoChannel="fal", videoModel=videochannels.FAL["model"],
                   videoProfile=dict(seg["videoProfile"], resolution=seg["params"]["resolution"],audio=seg["params"]["audio"]),
                   generationOrder=["A", "B", "C", "D", "E", "F", "G"],
                   assets=[dict(a,type=a["kind"]) for a in assets.values()],
                   segments=[dict(id="A", prompt="prompt.txt",duration_s=seg["params"]["duration"],
                                  references=[dict(asset_id=r["assetId"],label=r["label"],upload_order=n)
                                              for n,r in enumerate(seg["refs"],1)])])
    files = dict(inputs, **{"episode.json": canonical(episode), "prompt.txt": seg["prompt"].encode(),
                            "00_图文对照.html": b"demo"})
    for k, data in files.items():
        (root / k).write_bytes(data)
    m = dict(deliveryId="d", files={k:sha256_bytes(data) for k,data in files.items()})
    (root/"manifest.json").write_bytes(canonical(m))
    with sqlite3.connect(q.data/"workbench.sqlite") as db:
        db.execute("CREATE TABLE delivery(id,episode_id,relpath,manifest_hash,state)")
        db.execute("INSERT INTO delivery VALUES('d','E62','delivery',?,'deliverable')",(sha256_bytes(canonical(m)),))
    return episode


def clip(path, seconds=2):
    subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i",f"color=s=36x64:r=24:d={seconds}",
                    "-f","lavfi","-i",f"sine=d={seconds}","-c:v","libx264","-c:a","aac","-shortest",str(path)],check=True)
    return path.read_bytes()


def test_channel_settings_route_and_shared_capacity(queue, monkeypatch):
    q=queue
    before = videochannels.catalog(q)
    assert before["defaultId"] == "h3" and "simulated-a" not in json.dumps(before)
    custom = videochannels.save(q, dict(site="https://queue.invalid",uploadSite="https://storage.invalid",
                                        model="provider/other/reference",name="Custom",key="simulated-a"))["channels"][-1]
    with pytest.raises(ValueError,match="密钥"):
        videochannels.save(q,dict(custom,site="https://moved.invalid"))
    assert videochannels.set_default(q,custom["id"])["defaultId"] == custom["id"]
    assert videochannels.catalog(VideoQueue(q.data))["channels"][-1]["model"] == "provider/other/reference"
    def material(_,delivery):
        return ({"A":[]},lambda __:dict(videoChannel="fal" if delivery=="d" else custom["id"],
                                          videoProfile={"format":"happywan"}))
    monkeypatch.setattr(videoplan,"material",material)
    for delivery in ("d","other"):
        q.enqueue(delivery,"A",[])
    videochannels.set_default(q,"h3")
    launches=[]
    monkeypatch.setattr(q,"execute",lambda j,a,*_:launches.append((j["delivery"],a["site"])))
    q.dispatch()
    for thread in q.running.values():
        thread.join()
    assert launches == [("d","https://queue.fal.run")]
    assert q.view("other")["jobs"][0]["state"]=="排队中"
    assert q.view("d")["maxImageSlots"] == 50
    with q.db() as db:
        db.execute("UPDATE job SET state='已采用' WHERE delivery='d'")
    q.dispatch()
    for thread in q.running.values():
        thread.join()
    assert launches[-1] == ("other","https://queue.invalid")


def test_media_limits_and_independent_indices(tmp_path):
    source=prepared(50)
    seg,assets,inputs=source
    audio=tmp_path/"voice.wav"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=d=2",str(audio)],check=True)
    for kind,path,raw in [("video","clip.mp4",clip(tmp_path/"clip.mp4")),("audio","voice.wav",audio.read_bytes())]:
        assets[kind]=dict(kind=kind,path=path,name=path,sha256=sha256_bytes(raw))
        inputs[path]=raw
        seg["refs"].insert(1,dict(assetId=kind,label=kind.title()+" 1"))
    seg["prompt"]+=" Match Video 1 and Audio 1."
    body,groups=falvideo.compile_request(*source,videochannels.FAL)
    assert list(map(len,groups.values()))==[50,1,1] and body["audio"]
    with pytest.raises(ValueError,match="Image"):
        falvideo.compile_request(*prepared(51),videochannels.FAL)
    with pytest.raises(ValueError,match="参考"):
        falvideo.compile_request(*source,dict(videochannels.FAL,maxTotal=51))
    with pytest.raises(ValueError,match="画幅"):
        seg["params"]["ratio"]="2:3"
        falvideo.compile_request(*source,videochannels.FAL)


class Network:
    def __init__(self, payload=b"video"):
        self.calls=[]
        self.body=[]
        self.phases=["COMPLETED"]
        self.payload=payload
        self.failed_upload=False
        self.unknown=False
        self.download_interrupt=False
        self.uploads=[]
    def __call__(self, req):
        host, path, method=req.url.host,req.url.path,req.method
        self.calls.append((host,path,method))
        if host in ("queue.fal.run","rest.fal.ai"):
            assert req.headers["authorization"]=="Key simulated-a"
        elif host=="v3.fal.media":
            assert req.headers["authorization"]=="Bearer temporary-upload"
        else:
            assert "authorization" not in req.headers
        if host=="rest.fal.ai":
            if req.url.params.get("storage_type")=="gcs":
                return httpx.Response(400,json={"detail":"Invalid storage type"})
            assert method=="POST" and path=="/storage/auth/token"
            assert req.url.params.get("storage_type")=="fal-cdn-v3" and json.loads(req.content)=={}
            return httpx.Response(200,json=dict(token="temporary-upload",token_type="Bearer",
                base_url="https://v3.fal.media",expires_at="2099-01-01T00:00:00Z"))
        if host=="v3.fal.media":
            assert method=="POST" and path=="/files/upload" and req.content
            path="/"+req.headers.get("x-fal-file-name","unnamed")
            self.uploads.append(path)
            if path=="/2.png" and self.failed_upload:
                self.failed_upload=False
                raise httpx.ReadTimeout("interrupted")
            return httpx.Response(200,json={"access_url":"https://media.invalid"+path})
        if method=="HEAD":
            return httpx.Response(200)
        if method=="POST":
            self.body.append(json.loads(req.content))
            if self.unknown:
                raise httpx.ReadTimeout("unknown")
            return httpx.Response(202,json=dict(request_id="original",status_url="https://queue.fal.run/accepted/status",
                                                response_url="https://queue.fal.run/accepted"))
        if path=="/accepted/status":
            return httpx.Response(200,json=dict(status=self.phases.pop(0) if len(self.phases)>1 else self.phases[0]))
        if path=="/accepted":
            return httpx.Response(200,json=dict(video=dict(url="https://media.invalid/result?token=private")))
        assert path=="/result"
        if self.download_interrupt:
            self.download_interrupt=False
            return httpx.Response(503)
        return httpx.Response(200,content=self.payload)


def network(monkeypatch,net):
    monkeypatch.setattr(httpx,"Client",lambda **kwargs:REAL_CLIENT(transport=httpx.MockTransport(net),**kwargs))


def test_official_fal_storage_v3_upload_and_cache(tmp_path):
    net=Network()
    _,assets,inputs=prepared(2)
    assets["2"]["name"]="新开业烘焙店门前.png"
    with REAL_CLIENT(transport=httpx.MockTransport(net)) as client:
        hub=falvideo.FalQueue(client,"simulated-a",{"binding":{"keyFingerprint":"fp"}})
        for item in assets.values():
            raw=inputs[item["path"]]
            url=hub.upload(videochannels.FAL,item,raw,tmp_path)
            assert url.startswith("https://media.invalid/")
            assert hub.upload(videochannels.FAL,item,raw,tmp_path)==url
    assert net.calls==[("rest.fal.ai","/storage/auth/token","POST"),
                       ("v3.fal.media","/files/upload","POST"),("media.invalid","/1.png","HEAD"),
                       ("v3.fal.media","/files/upload","POST"),("media.invalid","/unnamed","HEAD")]
    assert not net.body
    records=list(tmp_path.glob("*.json"))
    assert len(records)==2
    for record in records:
        assert set(json.loads(record.read_bytes()))=={"url"}
        assert "temporary-upload" not in record.read_text() and "simulated-a" not in record.read_text()


def test_custom_storage_keeps_its_existing_protocol(tmp_path):
    _,assets,inputs=prepared(1)
    calls=[]
    def send(req):
        calls.append((req.method,req.url.host))
        if req.url.host=="storage.invalid":
            assert req.headers["authorization"]=="Key custom-key"
            assert req.url.path=="/storage/upload/initiate" and req.url.params["storage_type"]=="gcs"
            assert json.loads(req.content)==dict(file_name="1.png",content_type="image/png")
            return httpx.Response(200,json=dict(upload_url="https://uploads.invalid/1.png?token=private",
                                                file_url="https://media.invalid/1.png"))
        assert "authorization" not in req.headers and req.content==inputs["1.png"]
        return httpx.Response(200)
    with REAL_CLIENT(transport=httpx.MockTransport(send)) as client:
        hub=falvideo.FalQueue(client,"custom-key",{"binding":{"keyFingerprint":"custom"}})
        config=dict(videochannels.FAL,id="api-custom",uploadSite="https://storage.invalid")
        assert hub.upload(config,assets["1"],inputs["1.png"],tmp_path)=="https://media.invalid/1.png"
    assert calls==[("POST","storage.invalid"),("PUT","uploads.invalid")]


def test_v3_token_expiry_and_reference_types(tmp_path):
    import datetime
    issued=[]
    uploads=[]
    def send(req):
        if req.url.host=="rest.fal.ai":
            assert req.headers["authorization"]=="Key simulated-a"
            issued.append(f"token-{len(issued)+1}")
            return httpx.Response(200,json=dict(token=issued[-1],token_type="Bearer",
                expires_at="2099-01-01T00:00:00+00:00"))
        assert req.url.host=="v3.fal.media" and req.headers["authorization"]=="Bearer "+issued[-1]
        uploads.append((req.headers["content-type"],req.content))
        return httpx.Response(200,json={"access_url":"https://media.invalid/"+str(len(uploads))})
    with REAL_CLIENT(transport=httpx.MockTransport(send)) as client:
        hub=falvideo.FalQueue(client,"simulated-a",{"binding":{"keyFingerprint":"fp"}})
        for name,raw in [("sample.mp4",b"test video"),("sample.mp3",b"test audio")]:
            hub.upload(videochannels.FAL,dict(name=name,sha256=sha256_bytes(raw)),raw,tmp_path)
            hub._cdn_auth=(datetime.datetime.min.replace(tzinfo=datetime.timezone.utc),hub._cdn_auth[1])
    assert issued==["token-1","token-2"]
    assert uploads==[("video/mp4",b"test video"),("audio/mpeg",b"test audio")]


@pytest.mark.parametrize("failure",["token","upload","missing_url"])
def test_fal_v3_failure_does_not_cache_or_submit(queue,monkeypatch,failure):
    requests=[]
    def send(req):
        requests.append(req.url.host)
        if req.url.host=="rest.fal.ai":
            if failure=="token":
                return httpx.Response(503)
            return httpx.Response(200,json=dict(token="secret",token_type="Bearer",
                                               expires_at="2099-01-01T00:00:00Z"))
        assert req.url.host=="v3.fal.media"
        return httpx.Response(429 if failure=="upload" else 200,json={})
    network(monkeypatch,send)
    out=queue.directory("d","A",0)
    error=ValueError if failure=="missing_url" else videosegment.UploadRetryPending
    with pytest.raises(error):
        videosegment.generate(queue.data,"d","A",out,account(queue),workflow="model",
                              prepared=prepared(1),workbench_video=True)
    assert requests==(["rest.fal.ai"] if failure=="token" else ["rest.fal.ai","v3.fal.media"])
    assert not list((queue.data/"video-production"/".fal-media").glob("*.json"))
    assert json.loads((out/"trial.json").read_bytes())["status"]=="uploading"


@pytest.mark.parametrize("seconds,res,n,relative",[(35,"480p",11,"01-03/480p/HappyWan.mp4"),(22,"720p",14,"07-09/HappyWan.mp4")])
def test_request_replay_and_original_receipt(queue,monkeypatch,seconds,res,n,relative):
    q=queue
    source=prepared(n,seconds,res)
    episode=fixture_delivery(q,source)
    with q.db() as db:
        videobudget.register(q,db,"d",["A"])
        assert videobudget.limits(db,"d")["limit"]==21
    out=q.directory("d","A",0)
    ready,bindings=videosegment.prepare(q.data,"d","A",[],{},out)
    assert not bindings
    replay=os.getenv("ADW_FAL_REPLAY_DIR")
    payload=(Path(replay)/relative).read_bytes() if replay else clip(q.data/"local.mp4",seconds)
    net=Network(payload)
    net.phases=["IN_QUEUE","IN_PROGRESS","COMPLETED"]
    net.download_interrupt=True
    network(monkeypatch,net)
    who=account(q)
    stop=SimpleNamespace(wait=lambda _:False)
    videosegment.generate(q.data,"d","A",out,who,workflow=episode["videoModel"],prepared=ready,stop=stop,workbench_video=True)
    assert len(net.body)==1
    body=net.body[0]
    assert body==dict(prompt=source[0]["prompt"],duration=seconds,resolution=res,aspect_ratio="9:16",audio=True,
                      reference_image_urls=[f"https://media.invalid/{i}.png" for i in range(1,n+1)])
    text=(out/"trial.json").read_text()
    assert "simulated-a" not in text and "?token" not in text
    receipt=json.loads(text)
    assert receipt["task"]=="original" and receipt["prompt"]==source[0]["prompt"] and receipt["status"]=="downloaded"
    assert receipt["media"]["hasAudio"] and abs(float(receipt["media"]["format"]["duration"])-seconds)<.1
    assert sha256_bytes(payload)==receipt["sha256"]
    count=len(net.calls)
    videosegment.receive_existing("d","A",out,who,stop)
    assert len(net.calls)==count
    print(seconds, res, n, "images", receipt["media"]["format"]["duration"], "audio", receipt["media"]["hasAudio"])


def test_interrupted_upload_and_uncertain_submission(queue,monkeypatch):
    q=queue
    who=account(q)
    out=q.directory("d","A",0)
    net=Network()
    net.failed_upload=net.unknown=True
    network(monkeypatch,net)
    def run():
        videosegment.generate(q.data,"d","A",out,who,workflow="model",prepared=prepared(3,audio=False),workbench_video=True)
    with pytest.raises(videosegment.UploadRetryPending):
        run()
    with pytest.raises(ValueError,match="未确认"):
        run()
    with pytest.raises(ValueError,match="尚待核对"):
        run()
    assert net.uploads==["/1.png","/2.png","/2.png","/3.png"]
    assert len(net.body)==1 and not net.body[0]["audio"]
    assert json.loads((out/"trial.json").read_bytes())["status"]=="submitting"


def test_one_hour_recovery_after_account_edit_and_late_download(queue,monkeypatch):
    q=queue
    who=account(q)
    net=Network(clip(q.data/"result.mp4"))
    net.phases=["IN_PROGRESS"]
    now=[100.]
    clock=SimpleNamespace(time=lambda:now[0])
    for module in (cloudtask,videosegment,falvideo):
        monkeypatch.setattr(module,"time",clock)
    waits=[]
    def wait(seconds):
        now[0]+=seconds
        if seconds:waits.append(now[0])
        return False
    network(monkeypatch,net)
    out=q.directory("d","A",0)
    with pytest.raises(ValueError,match="已等待 1 小时"):
        videosegment.generate(q.data,"d","A",out,who,workflow="model",prepared=prepared(1,duration=2),
                              stop=SimpleNamespace(wait=wait),workbench_video=True)
    assert waits[-1]==3700 and 1900 in waits
    saved=json.loads((out/"trial.json").read_bytes())
    assert saved["task"]=="original" and saved["status"]=="timed_out" and saved["submittedAt"]==100
    videochannels.save(q,dict(id="fal",key="new-simulated"))
    with q.db() as db:
        old=videochannels.account(q,db,dict(channel="fal", model=who["model"]),saved)
    now[0]=3760
    net.phases=["COMPLETED"]
    videosegment.receive_existing("d","A",out,old,Event())
    assert len(net.body)==1 and json.loads((out/"trial.json").read_bytes())["status"]=="downloaded"
    assert not any("cancel" in path for _,path,_ in net.calls)


def test_fal_failure_and_h3_only_codes(queue,monkeypatch):
    net=Network()
    net.phases=["FAILED"]
    network(monkeypatch,net)
    out=queue.directory("d","A",0)
    with pytest.raises(ValueError,match="FAILED"):
        videosegment.generate(queue.data,"d","A",out,account(queue),workflow="model",prepared=prepared(1),workbench_video=True)
    saved=json.loads((out/"trial.json").read_bytes())
    assert saved["status"]=="cloud_failed"
    assert videosegment.video_query_status(dict(saved,status="query_error",code="807"))=="query_error"


def test_bound_frame_and_image_limit(queue,monkeypatch):
    from workbench.executors.fake import happywan_segment_text, FakeExecutor
    q=queue
    src=q.directory("d","src",0)
    src.mkdir(parents=True)
    raw=clip(src/"result.mp4")
    write_atomic(src/"expert/visual-review.json",canonical(dict(evidence=dict(sha256=sha256_bytes(raw)),
                 visualReview=dict(usableStart=0,usableEnd=2))))
    source=prepared(9)
    source[0]["videoProfile"]["maxImages"]=12
    source[0]["prompt"]=happywan_segment_text([dict(duration_ms=35000)],
                                              [dict(label=f"图片{i}") for i in range(1,10)])
    fixture_delivery(q,source)
    def edit(req):
        return dict(edits=[dict(shot=1,before="The subject moves into frame.",
                               after="The subject moves into frame beside the box in Image 10.")])
    executor=FakeExecutor("codex",[edit])
    monkeypatch.setattr(videosegment,"episode_expert",lambda *_:(executor,{}, {},q.data))
    dep=dict(slot=10,source="src",seconds=1.,note="沿用前段纸箱位置")
    slots={"src":[],"A":[dict(protected=i==1) for i in range(1,10)]}
    with pytest.raises(ValueError):
        q.validate_deps(slots,"A",[dep])
    with pytest.raises(ValueError):
        q.validate_deps(slots,"A",[dict(dep,slot=1)],12)
    q.validate_deps(slots,"A",[dep],12)
    out=q.directory("d","A",0)
    ready,bindings=videosegment.prepare(q.data,"d","A",[dep],{"src":src},out)
    assert bindings[0]["seconds"]==1 and bindings[0]["label"]=="Image 10"
    assert ready[0]["refs"][-1]["assetId"]==bindings[0]["imageHash"]
    assert ready[0]["prompt"].count("Image 10")==2
    net=Network(raw)
    network(monkeypatch,net)
    videosegment.generate(q.data,"d","A",out,account(q),workflow="model",prepared=ready,workbench_video=True)
    assert net.body[0]["reference_image_urls"][-1].endswith("state-frame-24.png")
    assert net.body[0]["prompt"]==ready[0]["prompt"]
    assert len(net.body[0]["reference_image_urls"])==10 and len(executor.calls)==1


def test_seven_happywan_segments_to_finecut(tmp_path,monkeypatch):
    import io,re
    from collections import Counter
    from helpers import Env
    from workbench import filmedit, videoimports, productionmusic
    from workbench.executors.fake import directed,FakeExecutor
    monkeypatch.setenv("ADW_ENV_FILE",str(tmp_path/".env"))
    env=Env(tmp_path)
    wb=env.wb
    q=VideoQueue(wb.store.root)
    wb.video_queue=q
    videochannels.save(q, dict(id="fal",key="simulated-a"))
    q.account("music","https://www.runninghub.ai","plus",1,"simulated-music")
    timings=[[2,1,2,2,2,3],[2,2,2,3],[2,2,2,2,1,3,2],[2,2,1,1,1],[1,2,2,2],[2,2,2,3],[2,2,2,2],[2,1,1,2],[2,2,2,2]]
    segments={f"G{i:02d}":[n*1000 for n in part] for i,part in enumerate(timings,1)}
    groups=[["G01"],["G02"],["G03"],["G04","G05","G06"],["G07"],["G08"],["G09"]]
    order=[g[0] for g in groups]
    case=env.full_episode(segments=segments,through_plan=True,
                          spec_overrides=dict(videoProfileId="happywan",videoChannel="fal"))
    eid=case["eid"]
    from helpers import saved_video_groups
    saved_video_groups(env,eid,groups)
    env.codex.script=[lambda r:directed(r,"codex")]*7
    job=wb.create_task(eid,"prompts","按段整理",prompt_images=False,executor={"create":{"provider":"codex"}})
    env.drain(job["runId"])
    with env.db() as db:
        run=dict(db.execute("SELECT * FROM run WHERE id=?",(job["runId"],)).fetchone())
        assert run["status"]=="succeeded",str(run)[-1000:]
    art=env.art(eid,"prompts")
    wb.adopt(art["id"],art["versions"][-1]["id"],None,"adopt-prompt",and_continue=True)
    env.save_adopt(eid,"publish",dict(title="First Night Shift",body="Afu takes his first night shift.",
        tags=["shiba"],suno_title="Night Shift",suno_style="lofi, quiet, 90 BPM",suno_exclude="vocals",
        cues=[dict(at="00:10.000",action="压低")]))
    trial=wb.deliver(eid,"trial","d-trial",segments=["G04"])["deliveryId"]
    delivery=wb.deliver(eid,"full","d-full")["deliveryId"]
    root=q.data/wb.delivery_view(delivery)["relpath"]
    ep=json.loads((root/"episode.json").read_bytes())
    assert ep["generationOrder"]==order and ep["design_duration_s"]==80
    with q.db() as db:
        videobudget.register(q,db,trial,["G04"])
        assert videobudget.limits(db,trial)["limit"]==21
        assert ep["generationSources"]["G04"]["segments"]==["G04","G05","G06"]
        with env.db() as source:
            videobudget.check_sources(db,source,q,eid,ep)
            changed=json.loads(json.dumps(ep))
            changed["generationSources"]["G04"]["shots"].pop()
            with pytest.raises(ValueError,match="原交付"):
                videobudget.check_sources(db,source,q,eid,changed)
        assert videobudget.limits(db,trial)["used"]==0
    def assess(req):
        if req.purpose in ("video_review","video_decision") and '"sourceSegments"' in req.prompt and '"G05"' in req.prompt:
            assert '"sources"' in req.prompt
        if req.purpose=="video_continuity":
            assert "G04" in req.prompt
            return dict(decisions=[dict(target=s,decision="独立生成",reason="现有参考足够",dependencies=[]) for s in order])
        if req.purpose=="video_review":
            duration=float(re.search(r"原片 ([\d.]+) 秒",req.prompt)[1])
            assert req.images and all(Path(x).is_file() for x in req.images)
            fields=dict(decision="采用",reason="隔离评审",observations=["测试画面"],usableStart=0,usableEnd=duration,
                        stateSecond=None,localChange="",affectedShots=[],carryForward=[],join="可直接剪",cutAdvice="")
            return {k:fields[k] for k in req.schema["properties"]}
        return directed(req,"codex")
    executor=FakeExecutor("codex",[assess]*30)
    def role(*_):return executor,{"provider":"codex"}, {},root
    monkeypatch.setattr(videosegment,"episode_expert",role)
    monkeypatch.setattr(videoplan,"episode_expert",role)
    assert videoplan.plan(q.data,delivery,q.root/delivery)==[]
    assert videoplan.plan(q.data,delivery,q.root/delivery)==[]
    q.enqueue_batch(delivery,[dict(segment=s,dependencies=[],automatic=True) for s in order],whole_episode=True)
    audio=q.data/"mock.wav"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=d=4",str(audio)],check=True)
    music_calls=[]
    def music(queue,job,acct):
        music_calls.append(acct["name"])
        with queue.db() as db:
            db.execute("UPDATE soundtrack SET audio=?,state='已就绪' WHERE delivery=?",(audio.name,delivery))
    monkeypatch.setattr(productionmusic,"generate",music)
    class BatchNetwork(Network):
        def __call__(self,req):
            if req.url.host=="queue.fal.run" and req.method=="POST":
                duration=json.loads(req.content)["duration"]
                self.payload=clip(tmp_path/f"clip-{len(self.body)}.mp4",duration)
                super().__call__(req)
                return httpx.Response(202,json=dict(request_id=f"task-{len(self.body)}",
                    status_url="https://queue.fal.run/accepted/status",response_url="https://queue.fal.run/accepted"))
            return super().__call__(req)
    net=BatchNetwork()
    network(monkeypatch,net)
    for i in range(7):
        q.dispatch()
        for t in q.running.values():t.join(30)
        jobs=q.view(delivery)["jobs"]
        assert jobs[i]["state"]=="已采用",[(j["segment"],j["state"],j["error"]) for j in jobs]
    q.dispatch()
    view=q.view(delivery)
    assert music_calls==["music"] and view["budget"]["used"]==7 and view["budget"]["reserved"]==0
    assert [b["duration"] for b in net.body]==[12,9,14,23,8,6,8]
    folder=q.root/delivery/"finecut"
    inputs=json.loads((folder/"inputs.json").read_bytes())
    assert [c["segment"] for c in inputs["clips"]]==order
    assert all(c["sha256"]==sha256_bytes((q.data/c["video"]).read_bytes()) for c in inputs["clips"])
    for _ in range(2):filmedit.advance(wb,q)
    state=filmedit.status(folder)
    assert state["state"]=="已出片",state
    assert abs(float(filmedit.probe(folder/"final.mp4")["format"]["duration"])-80)<.25
    calls=Counter(req.purpose for req in executor.calls)
    assert calls==dict(video_continuity=1,video_review=7,video_decision=7,finecut_plan=1,finecut_review=1,finecut_decision=1)
    with q.db() as db:
        before=dict(db.execute("SELECT segment,adopted FROM job WHERE delivery=?",(delivery,)))
    # Also verify an exact-length director import, paused handoff and resumption.
    replacement=clip(tmp_path/"full-import.mp4",23)
    choice=videoimports.import_clip(q,delivery,"G04",io.BytesIO(replacement),"full.mp4")
    assert choice["id"]=="import-"+sha256_bytes(replacement)
    assert not choice["affectedSegments"]
    q.dispatch()
    assert not (folder/"inputs.json").exists()
    q.pause(delivery,False)
    q.dispatch()
    refreshed=json.loads((folder/"inputs.json").read_bytes())
    assert [c["segment"] for c in refreshed["clips"]]==order
    assert refreshed["clips"][3]["sha256"]==sha256_bytes(replacement)
    assert len(net.body)==7 and Counter(req.purpose for req in executor.calls)==calls
    replacement=clip(tmp_path/"import.mp4",3)
    result=videoimports.import_clip(q,delivery,"G04",io.BytesIO(replacement),"replace.mp4")
    assert not result["affectedSegments"]
    with q.db() as db:
        after=dict(db.execute("SELECT segment,adopted FROM job WHERE delivery=?",(delivery,)))
    assert [s for s in order if before[s]!=after[s]]==["G04"]
    assert len(net.body)==7


@pytest.mark.parametrize("seconds",[23,30,30.04166,35.04166,45,45.04166])
def test_full_duration_frame_evidence(tmp_path,seconds):
    from workbench import videoreview
    path=tmp_path/"segment.mp4"
    clip(path,seconds)
    for whole_movie in (False,True):
        info,times,sheets=videoreview.frame_sheets(path,tmp_path/("imported" if whole_movie else "normal"),whole_movie=whole_movie)
        assert times[0]==0 and times[-1]>seconds-.4 and sheets[-1].is_file()
        assert float(info["format"]["duration"])==pytest.approx(seconds,abs=.002)


def test_remake_original_task_at_hour_and_late_recovery(tmp_path,monkeypatch):
    from workbench import remake,remake_compare
    store=remake.RemakeStore(tmp_path)
    sid="rmk_v27"
    store.save(dict(id=sid,code="R01",title="R01 · 恢复",projectId="demo",projectName="demo",step=4,
                    initialInstructions="",models={},video=dict(path=""),segments=[dict(id="S01",duration=2)],
                    assets=[],prompts={},videos={"S01":dict(status="generating",taskId="receipt",version=1,
                    startedAt=50,account="original")}))
    folder=remake_compare.run_dir(store,sid,"S01",1)
    write_atomic(folder/"trial.json",canonical(dict(taskId="receipt",account="original",workflowId="first",submittedAt=100)))
    who=dict(name="original",key="simulation",site="https://www.runninghub.ai",capacity=1)
    now=[3699.]
    def sleep(seconds):
        now[0]+=seconds
    monkeypatch.setattr(cloudtask,"time",SimpleNamespace(time=lambda:now[0],sleep=sleep))
    payload=clip(tmp_path/"late.mp4")
    calls=[]
    def requests(req):
        calls.append((req.method,now[0]))
        if req.method=="POST":
            assert json.loads(req.content)["taskId"]=="receipt"
            if now[0]<3760:return httpx.Response(200,json={"code":813})
            return httpx.Response(200,json={"code":0,"data":[dict(nodeId="214",fileType="mp4",fileUrl="https://media.invalid/late")]})
        return httpx.Response(200,content=payload)
    network(monkeypatch,requests)
    store._run_h3_segment_locked(sid,"S01",1,who,"first")
    result=store.load(sid)["videos"]["S01"]
    assert result["statusText"]==cloudtask.VIDEO_WAIT_MESSAGE and result["taskId"]=="receipt"
    assert cloudtask.timing(folder)["endedAt"]==3700 and calls==[("POST",3699)]
    assert store.recover_inflight_media()==[]
    now[0]=3760.
    store._run_h3_segment_locked(sid,"S01",1,who,"first")
    assert store.load(sid)["videos"]["S01"]["status"]=="done"
    assert calls==[("POST",3699),("POST",3760),("GET",3760)]


def test_revised_prompt_budget_precedes_upload_and_literal_is_not_a_reference(queue,monkeypatch):
    original=prepared(2)
    seg=original[0]
    seg["prompt"]+=' The sign reads “Image 99”.'
    seg["videoProfile"]["maxChars"]=len(seg["prompt"])
    assert falvideo.compile_request(*original,videochannels.FAL)[0]["prompt"]==seg["prompt"]
    seg["prompt"]+=' Hold until the bell rings.'
    net=Network()
    network(monkeypatch,net)
    with pytest.raises(ValueError,match="字符上限"):
        videosegment.generate(queue.data,"d","A",queue.directory("d","A",0),account(queue),workflow="model",
                              prepared=original,workbench_video=True)
    assert net.calls==[]


def test_fal_upload_cache_identity_and_expiration(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    seg,assets,inputs=prepared(1)
    item=assets["1"]
    content=inputs[item["path"]]
    net=Network()
    expire=[False]
    def send(req):
        if expire[0] and req.method=="HEAD":
            expire[0]=False
            return httpx.Response(410)
        return net(req)
    with REAL_CLIENT(transport=httpx.MockTransport(send)) as client:
        hub=falvideo.FalQueue(client,"simulated-a",{"binding":{"keyFingerprint":"fp"}})
        def upload(_):
            return hub.upload(videochannels.FAL,item,content,tmp_path)
        with ThreadPoolExecutor(max_workers=3) as pool:
            assert len(set(pool.map(upload,range(3))))==1
        assert len(net.uploads)==1
        expire[0]=True
        upload(0)
        assert len(net.uploads)==2
        changed=png_bytes(16,16,(2,3,4))
        hub.upload(videochannels.FAL,dict(item,sha256=sha256_bytes(changed)),changed,tmp_path)
        assert len(net.uploads)==3
        with pytest.raises(ValueError,match="原连接"):
            falvideo._address("https://other.invalid/requests/task","https://queue.fal.run")


@pytest.mark.parametrize("custom", [False, True])
def test_limits_are_template_only_even_with_old_channel_settings(queue, custom):
    """An old client or old account row cannot reinstate user-edited model caps."""
    stale = dict(maxSeconds=5, maxImages=1, maxVideos=0, maxAudios=0, maxTotal=1)
    values = (dict(site="https://queue.invalid", uploadSite="https://storage.invalid",
                   model="example/compatible", key="simulated-a") if custom else dict(id="fal"))
    catalog = videochannels.save(queue, dict(values, resolution="720p", audio=False, capacity=3))
    cid = catalog["channels"][-1]["id"]
    with queue.db() as db:
        def stored():
            return json.loads(db.execute("SELECT config FROM video_channel WHERE id=?", (cid,)).fetchone()[0])
        legacy = dict(stored(), **stale)
        db.execute("UPDATE video_channel SET config=? WHERE id=?", (json.dumps(legacy), cid))
        episode = dict(videoChannel=cid, videoProfile={"format":"happywan","maxImages":7},
                       assets=[dict(id=str(i),type="image") for i in range(3)],
                       segments=[dict(id="G01", duration_s=23, references=[dict(asset_id=str(i)) for i in range(3)])])
        assert videochannels.bind(queue,db,"isolated",episode)==7
        who=videochannels.account(queue,db,dict(channel=cid,model=legacy["model"]))
        assert falvideo.compile_request(*prepared(3,23),who["channel"])[0]["duration"]==23
        assert stored()==legacy
        episode["segments"][0]["duration_s"]=46
        with pytest.raises(ValueError,match="45"):
            videochannels.bind(queue,db,"too-long",episode)
        assert db.execute("SELECT count(*) FROM video_route").fetchone()[0]==1
    result=videochannels.save(queue,dict(id=cid,**stale))
    assert all(stale.keys().isdisjoint(c) for c in result["channels"])
    with queue.db() as db:
        updated=stored()
        assert stale.keys().isdisjoint(updated)
        assert updated["capacity"]==3 and updated["resolution"]=="720p" and updated["audio"] is False
        assert not db.execute("SELECT 1 FROM job").fetchone()
